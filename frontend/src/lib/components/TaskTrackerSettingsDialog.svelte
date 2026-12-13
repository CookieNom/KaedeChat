<script lang="ts">
  import TaskTrackerFieldSettings from './TaskTrackerFieldSettings.svelte';
  import type { TrackerField } from '$lib/task-tracker/types';
  import ColorPicker from './ColorPicker.svelte';
  import UnsavedChangesBar from './UnsavedChangesBar.svelte';
  import { t } from '$lib/ui/locale';

  import { entityKey } from '$lib/chat/refs';
  import { trackerColor } from '$lib/task-tracker/board';
  import type {
    CreateTrackerLaneRequest,
    TrackerBoard,
    TrackerLane,
    UpdateTrackerLaneRequest
  } from '$lib/task-tracker/types';
  import { portal } from '$lib/ui/portal';
  import { onMount, untrack } from 'svelte';
  import Icon from './Icon.svelte';

  type DraftLane = {
    key: string;
    existing: TrackerLane | null;
    name: string;
    color: string;
    completed: boolean;
  };

  let {
    board,
    lanes,
    busy = false,
    error = '',
    onSaveBoard,
    onPrefix,
    onFields,
    onCreateLane,
    onUpdateLane,
    onMoveLane,
    onDeleteLane,
    onClose
  }: {
    board: TrackerBoard;
    lanes: TrackerLane[];
    busy?: boolean;
    error?: string;
    onSaveBoard?: (patch: {
      key_prefix?: string;
      custom_fields?: TrackerField[];
    }) => Promise<void> | void;
    onFields?: (fields: TrackerField[]) => Promise<void> | void;
    onPrefix: (prefix: string) => Promise<void> | void;
    onCreateLane: (request: CreateTrackerLaneRequest) => Promise<void> | void;
    onUpdateLane: (lane: TrackerLane, patch: UpdateTrackerLaneRequest) => Promise<void> | void;
    onMoveLane: (lane: TrackerLane, position: number) => Promise<void> | void;
    onDeleteLane: (lane: TrackerLane) => Promise<void> | void;
    onClose: () => void;
  } = $props();

  function cloneFields(source: TrackerField[] | undefined): TrackerField[] {
    return (source ?? []).map((field) => ({ ...field, options: [...field.options] }));
  }

  function lanesToDrafts(source: TrackerLane[]): DraftLane[] {
    return source.map((lane) => ({
      key: entityKey(lane),
      existing: lane,
      name: lane.name,
      color: trackerColor(lane.color),
      completed: lane.completed
    }));
  }

  const initialBoard = untrack(() => board);
  const initialLanes = untrack(() => lanes);
  let prefix = $state(initialBoard.key_prefix);
  let draftFields = $state<TrackerField[]>(cloneFields(initialBoard.custom_fields));
  let draftLanes = $state<DraftLane[]>(lanesToDrafts(initialLanes));
  let laneName = $state('');
  let laneColor = $state('#3b82f6');
  let laneCompleted = $state(false);
  let nextDraftLaneId = 0;
  let deleteConfirmKey = $state('');
  let dialog = $state<HTMLElement | null>(null);
  let prefixInput = $state<HTMLInputElement | null>(null);
  let laneListEl = $state<HTMLElement | null>(null);
  let dragPointer = $state.raw<{ id: number; key: string } | null>(null);
  let draggedLaneKey = $state('');
  let dropBoundary = $state(-1);
  let saving = $state(false);
  let leaveAttempted = $state(false);
  let attentionNonce = $state(0);
  let resetNonce = $state(0);
  let fieldDraftPending = $state(false);

  const isBusy = $derived(busy || saving);

  function parseColor(value: string): number {
    return Number.parseInt(value.replace(/^#/, ''), 16);
  }

  const prefixDirty = $derived(prefix.trim().toUpperCase() !== board.key_prefix);
  const fieldsDirty = $derived(
    JSON.stringify(draftFields) !== JSON.stringify(board.custom_fields ?? [])
  );
  const lanesDirty = $derived.by(() => {
    if (draftLanes.length !== lanes.length) return true;
    for (let i = 0; i < draftLanes.length; i += 1) {
      const draft = draftLanes[i];
      const saved = lanes[i];
      if (!draft.existing || entityKey(draft.existing) !== entityKey(saved)) return true;
      if (draft.name.trim() !== saved.name) return true;
      if (parseColor(draft.color) !== saved.color) return true;
      if (draft.completed !== saved.completed) return true;
    }
    return false;
  });
  const hasNewLaneDraft = $derived(laneName.trim().length > 0);
  const dirty = $derived(
    prefixDirty || fieldsDirty || lanesDirty || hasNewLaneDraft || fieldDraftPending
  );

  const prefixValid = $derived(/^[A-Za-z][A-Za-z0-9]{1,9}$/.test(prefix.trim()));
  const lanesValid = $derived(
    (draftLanes.length > 0 || hasNewLaneDraft) &&
      draftLanes.every((lane) => lane.name.trim().length > 0)
  );
  const canSave = $derived(prefixValid && lanesValid && !fieldDraftPending);
  const invalidReason = $derived.by(() => {
    if (fieldDraftPending) return 'Finish or cancel the custom field edit before saving.';
    if (!prefixValid)
      return 'Task key prefix must be 2–10 letters or numbers starting with a letter.';
    if (!lanesValid)
      return 'Every status needs a name, and the board must keep at least one status.';
    return '';
  });

  function syncDraftsFromProps() {
    prefix = board.key_prefix;
    draftFields = cloneFields(board.custom_fields);
    draftLanes = lanesToDrafts(lanes);
    laneName = '';
    laneColor = '#3b82f6';
    laneCompleted = false;
    deleteConfirmKey = '';
  }

  $effect(() => {
    // Keep drafts aligned with incoming server updates when the user has no unsaved edits.
    const nextPrefix = board.key_prefix;
    const nextFields = board.custom_fields;
    const nextLanes = lanes;
    if (untrack(() => saving || dirty)) {
      return;
    }
    prefix = nextPrefix;
    draftFields = cloneFields(nextFields);
    draftLanes = lanesToDrafts(nextLanes);
  });

  $effect(() => {
    if (!dirty && leaveAttempted) {
      leaveAttempted = false;
    }
  });

  onMount(() => prefixInput?.focus());

  function addDraftLane() {
    const trimmed = laneName.trim();
    if (!trimmed || isBusy) return;
    nextDraftLaneId += 1;
    draftLanes = [
      ...draftLanes,
      {
        key: `draft:${nextDraftLaneId}`,
        existing: null,
        name: trimmed,
        color: laneColor,
        completed: laneCompleted
      }
    ];
    laneName = '';
    laneCompleted = false;
  }

  function moveDraftLane(index: number, offset: number) {
    const target = index + offset;
    if (isBusy || target < 0 || target >= draftLanes.length) return;
    const next = [...draftLanes];
    [next[index], next[target]] = [next[target], next[index]];
    draftLanes = next;
  }

  function locateSettingsLaneDrop(clientY: number) {
    const items = Array.from(
      laneListEl?.querySelectorAll<HTMLElement>('[data-settings-lane-index]') ?? []
    );
    if (!items.length) {
      dropBoundary = -1;
      return;
    }
    for (const item of items) {
      const bounds = item.getBoundingClientRect();
      if (clientY < bounds.top + bounds.height / 2) {
        dropBoundary = Number(item.dataset.settingsLaneIndex);
        return;
      }
    }
    dropBoundary = items.length;
  }

  function clearLaneDrag() {
    dragPointer = null;
    draggedLaneKey = '';
    dropBoundary = -1;
  }

  function startLaneDrag(event: PointerEvent, key: string) {
    if (!event.isPrimary || event.button !== 0 || isBusy || draftLanes.length < 2) return;
    event.preventDefault();
    dragPointer = { id: event.pointerId, key };
    draggedLaneKey = key;
    (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId);
    locateSettingsLaneDrop(event.clientY);
  }

  function moveLaneDrag(event: PointerEvent) {
    if (dragPointer?.id !== event.pointerId) return;
    locateSettingsLaneDrop(event.clientY);
  }

  function releaseLaneDrag(event: PointerEvent) {
    if (dragPointer?.id !== event.pointerId) return;
    locateSettingsLaneDrop(event.clientY);
    const key = dragPointer.key;
    const boundary = dropBoundary;
    clearLaneDrag();
    if (isBusy || boundary < 0) return;
    const sourceIndex = draftLanes.findIndex((candidate) => candidate.key === key);
    if (sourceIndex < 0) return;
    const bounded = Math.max(0, Math.min(boundary, draftLanes.length));
    const position = bounded > sourceIndex ? bounded - 1 : bounded;
    if (position === sourceIndex) return;
    const next = [...draftLanes];
    const [moved] = next.splice(sourceIndex, 1);
    next.splice(position, 0, moved);
    draftLanes = next;
  }

  function removeDraftLane(key: string) {
    if (isBusy) return;
    draftLanes = draftLanes.filter((lane) => lane.key !== key);
    deleteConfirmKey = '';
  }

  function deleteLaneBlockReason(lane: DraftLane): string {
    if (lane.existing && lane.existing.task_count > 0) return 'Move or delete every task first';
    if (draftLanes.length <= 1) return 'A tracker must keep at least one status';
    return '';
  }

  async function saveAll() {
    if (isBusy || !dirty || !canSave) return;
    saving = true;
    try {
      const effectiveLanes = hasNewLaneDraft
        ? [
            ...draftLanes,
            {
              key: `draft:${++nextDraftLaneId}`,
              existing: null,
              name: laneName.trim(),
              color: laneColor,
              completed: laneCompleted
            }
          ]
        : [...draftLanes];

      if (hasNewLaneDraft) {
        draftLanes = effectiveLanes;
        laneName = '';
        laneCompleted = false;
      }

      if (prefixDirty || fieldsDirty) {
        const nextPrefix = prefix.trim().toUpperCase();
        if (onSaveBoard) {
          await onSaveBoard({
            ...(prefixDirty ? { key_prefix: nextPrefix } : {}),
            ...(fieldsDirty ? { custom_fields: draftFields } : {})
          });
        } else {
          if (prefixDirty) await onPrefix(nextPrefix);
          if (!error && fieldsDirty) await onFields?.(draftFields);
        }
        if (error) return;
      }

      const keptExistingKeys = new Set(
        effectiveLanes
          .filter((lane): lane is DraftLane & { existing: TrackerLane } => lane.existing !== null)
          .map((lane) => entityKey(lane.existing))
      );

      for (const saved of lanes) {
        if (!keptExistingKeys.has(entityKey(saved))) {
          await onDeleteLane(saved);
          if (error) return;
        }
      }

      for (const draft of effectiveLanes) {
        if (!draft.existing) continue;
        const trimmedName = draft.name.trim();
        const colorInt = parseColor(draft.color);
        if (
          trimmedName !== draft.existing.name ||
          colorInt !== draft.existing.color ||
          draft.completed !== draft.existing.completed
        ) {
          await onUpdateLane(draft.existing, {
            name: trimmedName,
            color: colorInt,
            completed: draft.completed
          });
          if (error) return;
        }
      }

      for (const draft of effectiveLanes) {
        if (draft.existing) continue;
        await onCreateLane({
          name: draft.name.trim(),
          color: parseColor(draft.color),
          completed: draft.completed
        });
        if (error) return;
      }

      // Apply any reordering among existing lanes that changed relative order.
      const desiredExistingOrder = effectiveLanes
        .filter((lane): lane is DraftLane & { existing: TrackerLane } => lane.existing !== null)
        .map((lane) => entityKey(lane.existing));
      const currentExistingOrder = lanes
        .filter((lane) => keptExistingKeys.has(entityKey(lane)))
        .map((lane) => entityKey(lane));

      const orderChanged =
        desiredExistingOrder.length === currentExistingOrder.length &&
        desiredExistingOrder.some((key, idx) => key !== currentExistingOrder[idx]);

      if (orderChanged) {
        for (let targetIndex = 0; targetIndex < desiredExistingOrder.length; targetIndex += 1) {
          const targetKey = desiredExistingOrder[targetIndex];
          const liveIndex = lanes.findIndex((lane) => entityKey(lane) === targetKey);
          if (liveIndex !== -1 && liveIndex !== targetIndex) {
            await onMoveLane(lanes[liveIndex], targetIndex);
            if (error) return;
          }
        }
      }

      leaveAttempted = false;
      syncDraftsFromProps();
    } finally {
      saving = false;
    }
  }

  function requestClose() {
    if (isBusy) return;
    if (dirty) {
      leaveAttempted = true;
      attentionNonce += 1;
      return;
    }
    onClose();
  }

  function discardChanges() {
    if (isBusy) return;
    const shouldClose = leaveAttempted;
    syncDraftsFromProps();
    resetNonce += 1;
    fieldDraftPending = false;
    leaveAttempted = false;
    if (shouldClose) {
      onClose();
    }
  }

  function keydown(event: KeyboardEvent) {
    if (event.key === 'Escape' && !isBusy) {
      event.preventDefault();
      requestClose();
      return;
    }
    if (event.key !== 'Tab' || !dialog) return;
    const focusable = Array.from(
      dialog.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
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

<svelte:window onkeydown={keydown} />

<div class="tracker-settings-layer" use:portal>
  <button
    class="tracker-settings-backdrop"
    type="button"
    aria-label={$t('ui_close_tracker_settings_fa6f09c6')}
    disabled={isBusy}
    onclick={requestClose}
  ></button>
  <div
    bind:this={dialog}
    class="tracker-settings-dialog"
    role="dialog"
    aria-modal="true"
    aria-labelledby="tracker-settings-title"
    aria-busy={isBusy}
  >
    <header>
      <div>
        <span>{$t('ui_task_tracker_b7794464')}</span>
        <h2 id="tracker-settings-title">{$t('ui_board_settings_f6275e06')}</h2>
      </div>
      <button
        type="button"
        disabled={isBusy}
        aria-label={$t('ui_close_7d9eb7ac')}
        onclick={requestClose}
      >
        <Icon name="x" size={20} />
      </button>
    </header>

    <div class="tracker-settings-content">
      <div class="prefix-card">
        <label>
          <span>{$t('ui_task_key_prefix_f14da226')}</span>
          <input
            bind:this={prefixInput}
            bind:value={prefix}
            minlength="2"
            maxlength="10"
            pattern="[A-Za-z][A-Za-z0-9]*"
            autocomplete="off"
            required
            disabled={isBusy}
          />
          <small
            >{$t('ui_used_for_task_keys_such_as_value0_42_changing_ec3a5a39', {
              value0: String(prefix.trim().toUpperCase() || 'TASK')
            })}</small
          >
        </label>
      </div>

      <TaskTrackerFieldSettings
        fields={draftFields}
        busy={isBusy}
        {resetNonce}
        bind:hasPendingEdit={fieldDraftPending}
        onSave={(next) => {
          draftFields = next;
        }}
      />

      <section class="lane-settings" aria-labelledby="lane-settings-title">
        <div class="section-heading">
          <div>
            <h3 id="lane-settings-title">{$t('ui_statuses_b5c3b907')}</h3>
            <p>{$t('ui_statuses_are_ordered_from_the_start_of_work_t_943f7c49')}</p>
          </div>
          <span>{draftLanes.length}</span>
        </div>
        <div class="lane-list" bind:this={laneListEl}>
          {#each draftLanes as lane, index (lane.key)}
            {@const deleteBlocked = deleteLaneBlockReason(lane)}
            <article
              data-settings-lane-index={index}
              class:dragging={draggedLaneKey === lane.key}
              class:drop-before={draggedLaneKey !== '' && dropBoundary === index}
              class:drop-after={draggedLaneKey !== '' &&
                dropBoundary === draftLanes.length &&
                index + 1 === draftLanes.length}
            >
              {#if draftLanes.length > 1}
                <span
                  class="lane-drag-handle"
                  class:disabled={isBusy}
                  aria-hidden="true"
                  onpointerdown={(event) => startLaneDrag(event, lane.key)}
                  onpointermove={moveLaneDrag}
                  onpointerup={releaseLaneDrag}
                  onpointercancel={clearLaneDrag}
                  onlostpointercapture={clearLaneDrag}>⠿</span
                >
              {/if}
              <ColorPicker
                bind:value={lane.color}
                label={`Color for ${lane.name || 'status'}`}
                disabled={isBusy}
              />
              <label class="lane-name">
                <span class="visually-hidden">{$t('ui_status_name_9d1ac7a5')}</span>
                <input bind:value={lane.name} maxlength="100" required disabled={isBusy} />
              </label>
              <label class="completed-toggle">
                <input bind:checked={lane.completed} type="checkbox" disabled={isBusy} />
                {$t('ui_completed_22a970d2')}
              </label>
              <div class="lane-actions">
                <button
                  type="button"
                  aria-label={`Move ${lane.name} up`}
                  title={$t('ui_move_up_c66feb5e')}
                  disabled={isBusy || index === 0}
                  onclick={() => moveDraftLane(index, -1)}>↑</button
                >
                <button
                  type="button"
                  aria-label={`Move ${lane.name} down`}
                  title={$t('ui_move_down_40bb50da')}
                  disabled={isBusy || index === draftLanes.length - 1}
                  onclick={() => moveDraftLane(index, 1)}>↓</button
                >
                {#if deleteConfirmKey === lane.key}
                  <button
                    class="danger"
                    type="button"
                    disabled={isBusy || Boolean(deleteBlocked)}
                    title={deleteBlocked || $t('ui_confirm_delete_da00fa96')}
                    onclick={() => removeDraftLane(lane.key)}>{$t('ui_confirm_eebdd24a')}</button
                  >
                  <button type="button" disabled={isBusy} onclick={() => (deleteConfirmKey = '')}
                    >{$t('ui_keep_183f00f4')}</button
                  >
                {:else}
                  <button
                    class="icon-action danger"
                    type="button"
                    aria-label={`Delete ${lane.name}`}
                    disabled={isBusy || Boolean(deleteBlocked)}
                    title={deleteBlocked || $t('ui_delete_status_bb9cdd89')}
                    onclick={() => (deleteConfirmKey = lane.key)}
                  >
                    <Icon name="trash" size={15} />
                  </button>
                {/if}
              </div>
            </article>
          {/each}
        </div>

        <form
          class="new-lane-form"
          onsubmit={(event) => {
            event.preventDefault();
            addDraftLane();
          }}
        >
          <ColorPicker
            bind:value={laneColor}
            label={$t('ui_new_status_color_c6d17406')}
            disabled={isBusy}
          />
          <label>
            <span class="visually-hidden">{$t('ui_new_status_name_26814d10')}</span>
            <input
              bind:value={laneName}
              maxlength="100"
              placeholder={$t('ui_new_status_be57ae1f')}
              autocomplete="off"
              required
              disabled={isBusy}
            />
          </label>
          <label class="completed-toggle">
            <input bind:checked={laneCompleted} type="checkbox" disabled={isBusy} />{$t(
              'ui_completed_22a970d2'
            )}
          </label>
          <button disabled={isBusy || !laneName.trim()}>
            <Icon name="plus" size={16} />{$t('ui_add_status_6d04ba00')}
          </button>
        </form>
      </section>

      {#if error}<p class="settings-error" role="alert">{error}</p>{/if}
    </div>

    <UnsavedChangesBar
      visible={dirty || saving}
      attention={leaveAttempted}
      {attentionNonce}
      saving={isBusy}
      {canSave}
      {invalidReason}
      {error}
      placement="sticky"
      saveLabel={$t('ui_save_changes_dd0ae7a5')}
      savingLabel={$t('ui_saving_23e39291')}
      discardLabel={leaveAttempted ? 'Discard & close' : 'Discard'}
      attentionMessage="Save or discard your changes before closing."
      onSave={saveAll}
      onDiscard={discardChanges}
    />
  </div>
</div>

<style>
  .tracker-settings-layer {
    position: fixed;
    z-index: 1200;
    inset: 0;
    display: grid;
    place-items: center;
    padding: 1rem;
  }

  .tracker-settings-backdrop {
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    border: 0;
    background: rgb(4 8 15 / 72%);
    backdrop-filter: blur(3px);
  }

  .tracker-settings-dialog {
    position: relative;
    width: min(820px, 100%);
    max-height: min(820px, calc(100dvh - 2rem));
    overflow: auto;
    border: 1px solid var(--line);
    border-radius: 16px;
    background: var(--surface-raised);
    box-shadow: var(--shadow-lg);
  }

  header,
  .section-heading,
  .new-lane-form,
  article,
  .lane-actions {
    display: flex;
    align-items: center;
  }

  header {
    position: sticky;
    z-index: 3;
    top: 0;
    justify-content: space-between;
    gap: 1rem;
    border-bottom: 1px solid var(--line-soft);
    padding: 1rem 1.1rem;
    background: color-mix(in srgb, var(--surface-raised) 96%, transparent);
    backdrop-filter: blur(12px);
  }

  header span {
    color: var(--text-muted);
    font-size: 0.68rem;
    font-weight: 800;
    letter-spacing: 0.08em;
    text-transform: uppercase;
  }

  h2,
  h3,
  p {
    margin: 0;
  }

  h2 {
    margin-top: 0.15rem;
    font-size: 1.25rem;
  }

  header > button,
  .new-lane-form > button,
  .lane-actions button {
    display: inline-flex;
    min-height: 36px;
    align-items: center;
    justify-content: center;
    gap: 0.35rem;
    border: 0;
    border-radius: 8px;
    padding: 0.5rem 0.7rem;
    color: var(--text-soft);
    background: var(--surface-subtle);
    font: inherit;
    font-size: 0.72rem;
    font-weight: 730;
    cursor: pointer;
  }

  header > button,
  .lane-actions .icon-action {
    width: 38px;
    padding: 0;
    background: transparent;
  }

  .tracker-settings-content {
    display: grid;
    gap: 1.25rem;
    padding: 1.1rem;
  }

  .prefix-card {
    display: grid;
    border: 1px solid var(--line-soft);
    border-radius: 12px;
    padding: 0.9rem;
    background: var(--surface-subtle);
  }

  label {
    display: grid;
    min-width: 0;
    flex: 1;
    gap: 0.4rem;
    color: var(--text-soft);
    font-size: 0.72rem;
    font-weight: var(--weight-bold);
  }

  label small,
  .section-heading p {
    color: var(--text-muted);
    font-size: 0.67rem;
    font-weight: 500;
  }

  input:not([type='checkbox']) {
    width: 100%;
    min-height: 40px;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 0 0.7rem;
    color: var(--text);
    background: var(--surface-raised);
    font: inherit;
  }

  .lane-settings {
    display: grid;
    gap: 0.75rem;
  }

  .section-heading {
    justify-content: space-between;
    gap: 1rem;
  }

  .section-heading > span {
    display: grid;
    min-width: 30px;
    min-height: 26px;
    place-items: center;
    border-radius: 7px;
    color: var(--text-muted);
    background: var(--surface-subtle);
    font-size: 0.7rem;
    font-weight: 800;
  }

  .lane-list {
    display: grid;
    gap: 0.45rem;
  }

  article,
  .new-lane-form {
    position: relative;
    min-width: 0;
    gap: 0.65rem;
    border: 1px solid var(--line-soft);
    border-radius: 10px;
    padding: 0.65rem;
    background: var(--surface-subtle);
  }

  article.dragging {
    opacity: 0.45;
  }

  article.drop-before::after,
  article.drop-after::after {
    content: '';
    position: absolute;
    pointer-events: none;
    inset-inline: 0.35rem;
    top: -0.28rem;
    height: 2px;
    border-radius: 999px;
    background: var(--accent);
    box-shadow: 0 0 8px color-mix(in srgb, var(--accent) 55%, transparent);
  }

  article.drop-after::after {
    top: auto;
    bottom: -0.28rem;
  }

  .lane-drag-handle {
    display: inline-grid;
    width: 18px;
    height: 28px;
    flex: 0 0 auto;
    place-items: center;
    color: var(--text-muted);
    font-size: 1rem;
    line-height: 1;
    cursor: grab;
    user-select: none;
    touch-action: none;
  }

  .lane-drag-handle:active {
    cursor: grabbing;
  }

  .lane-drag-handle.disabled {
    opacity: 0.4;
    cursor: default;
  }

  .lane-name {
    min-width: 130px;
  }

  .completed-toggle {
    display: flex;
    flex: 0 0 auto;
    align-items: center;
    gap: 0.4rem;
    white-space: nowrap;
  }

  .lane-actions {
    flex: 0 1 auto;
    justify-content: flex-end;
    gap: 0.3rem;
    margin-left: auto;
  }

  .lane-actions .danger,
  .settings-error {
    color: var(--danger);
  }

  .new-lane-form > label:not(.completed-toggle) {
    min-width: 150px;
  }

  .settings-error {
    border: 1px solid color-mix(in srgb, var(--danger) 45%, var(--line));
    border-radius: 9px;
    padding: 0.7rem;
    background: var(--danger-soft);
    font-size: 0.75rem;
  }

  button:disabled,
  input:disabled {
    cursor: not-allowed;
    opacity: 0.55;
  }

  @media (max-width: 720px) {
    .tracker-settings-layer {
      align-items: end;
      padding: 0;
    }

    .tracker-settings-dialog {
      width: 100%;
      max-height: 94dvh;
      border-radius: 18px 18px 0 0;
    }

    article,
    .new-lane-form {
      align-items: stretch;
      flex-wrap: wrap;
    }

    .lane-name,
    .new-lane-form > label:not(.completed-toggle) {
      min-width: calc(100% - 50px);
    }

    .lane-actions {
      width: 100%;
      justify-content: flex-start;
      margin-left: 48px;
    }
  }
</style>
