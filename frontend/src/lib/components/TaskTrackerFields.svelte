<script lang="ts">
  import UploadProgress from './UploadProgress.svelte';
  import { api } from '$lib/api/client';
  import { uploadObject, type UploadTicket } from '$lib/media/uploads';
  import { prepareImageUpload, scrubImageMetadata } from '$lib/media/privacy-metadata';
  import { completeScannedMediaResource } from '$lib/media/scanned';
  import { onDestroy } from 'svelte';
  import { SvelteMap } from 'svelte/reactivity';
  import TaskTrackerAttachment from './TaskTrackerAttachment.svelte';
  import Icon from './Icon.svelte';
  import type {
    TrackerComment,
    TrackerField,
    TrackerValues,
    TrackerAttachment,
    TrackerTask
  } from '$lib/task-tracker/types';
  import type { GuildMemberSummary, UserSummary } from '$lib/chat/types';
  import { chatEntities } from '$lib/stores/entities.svelte';
  import { entityKey, entityRef } from '$lib/chat/refs';
  import GuildMemberPicker from './GuildMemberPicker.svelte';
  let {
    fields,
    channelRef,
    savedTask = null,
    uploading = $bindable(false),
    values = $bindable({}),
    guildRef = null,
    members = [],
    currentUser = null,
    canAssign = false,
    disabled = false
  }: {
    fields: TrackerField[];
    channelRef: string;
    savedTask?: TrackerTask | null;
    uploading?: boolean;
    values?: TrackerValues;
    guildRef?: string | null;
    members?: GuildMemberSummary[];
    currentUser?: UserSummary | null;
    canAssign?: boolean;
    disabled?: boolean;
  } = $props();
  const channels = $derived(
    chatEntities.channels.values.filter(
      (c) => `${c.guild_id}@${c.guild_domain}` === guildRef && c.type !== 4
    )
  );
  function comments(field: TrackerField) {
    const entries = (values[field.id] ?? []) as (TrackerComment | string)[];
    return {
      saved: entries.filter((entry): entry is TrackerComment => typeof entry !== 'string'),
      draft: entries.find((entry) => typeof entry === 'string') ?? ''
    };
  }
  function selected(field: TrackerField): string[] {
    return (values[field.id] as string[]) ?? [];
  }
  function files(field: TrackerField): TrackerAttachment[] {
    return (values[field.id] as TrackerAttachment[]) ?? [];
  }
  function reportTarget(attachment: TrackerAttachment) {
    if (!savedTask) return;
    for (const field of fields) {
      if (field.type !== 'attachments') continue;
      const saved = savedTask.custom_values?.[field.id];
      if (!Array.isArray(saved)) continue;
      const index = saved.findIndex(
        (item) =>
          typeof item === 'object' &&
          !('text' in item) &&
          (attachment.id ? item.id === attachment.id : item.url === attachment.url)
      );
      if (index >= 0)
        return {
          ref: entityRef(savedTask),
          type: 'task' as const,
          context: `Task ${attachment.type} · Channel ${channelRef} · Task ${savedTask.key} (${entityRef(savedTask)}) · Field ${field.id} · Attachment #${index + 1} (${attachment.id ?? 'external link'})`
        };
    }
  }
  function filesById(fieldId: string): TrackerAttachment[] {
    return (values[fieldId] as TrackerAttachment[]) ?? [];
  }
  let urls = $state<Record<string, string>>({});
  let names = $state<Record<string, string>>({});
  let kinds = $state<Record<string, TrackerAttachment['type']>>({});
  let manualKinds = $state<Record<string, boolean>>({});
  let activeAttachmentFieldId = $state('');
  let draggedAttachment = $state<{ fieldId: string; index: number } | null>(null);
  let dropTargetFieldId = $state('');
  let snap = $state<{ slot: number; after: boolean; vertical: boolean } | null>(null);
  const uploadQueue: Array<{ fieldId: string; files: File[] }> = [];
  // Svelte proxies attachment objects when assigning them to the form.
  const attachmentFingerprints = new SvelteMap<string, string>();
  let activeUpload = $state<{ fieldId: string; filename: string; progress: number } | null>(null);
  const controller = new AbortController();
  onDestroy(() => controller.abort());

  async function fileFingerprint(file: File): Promise<string> {
    // Avoid buffering oversized files in memory just to detect duplicates.
    if (
      file.size <= 32 * 1024 * 1024 &&
      typeof crypto !== 'undefined' &&
      crypto.subtle &&
      typeof file.arrayBuffer === 'function'
    ) {
      try {
        const buffer = await file.arrayBuffer();
        const digest = await crypto.subtle.digest('SHA-256', buffer);
        return Array.from(new Uint8Array(digest), (byte) =>
          byte.toString(16).padStart(2, '0')
        ).join('');
      } catch {
        // Fall back to metadata signature when subtle crypto is unavailable.
      }
    }
    return `${file.name}:${file.size}:${file.type}:${file.lastModified}`;
  }

  function hasDuplicateAttachment(
    fieldId: string,
    candidate: { id?: string; url?: string; fingerprint?: string }
  ): boolean {
    const existing = filesById(fieldId);
    return existing.some((item) => {
      if (candidate.id && item.id === candidate.id) return true;
      if (candidate.url && item.url === candidate.url) return true;
      if (
        candidate.fingerprint &&
        item.id &&
        attachmentFingerprints.get(item.id) === candidate.fingerprint
      ) {
        return true;
      }
      return false;
    });
  }

  function hasDuplicateInTask(candidate: {
    id?: string;
    url?: string;
    fingerprint?: string;
  }): boolean {
    return fields
      .filter((field) => field.type === 'attachments')
      .some((field) => hasDuplicateAttachment(field.id, candidate));
  }

  const IMAGE_EXTENSIONS = new Set([
    'png',
    'jpg',
    'jpeg',
    'gif',
    'webp',
    'avif',
    'heic',
    'heif',
    'bmp',
    'svg',
    'ico'
  ]);
  const VIDEO_EXTENSIONS = new Set(['mp4', 'm4v', 'mov', 'webm', 'ogv', 'mkv', 'avi']);
  const AUDIO_EXTENSIONS = new Set([
    'mp3',
    'ogg',
    'oga',
    'opus',
    'wav',
    'm4a',
    'aac',
    'flac',
    'weba'
  ]);
  const EXTENSION_MIME: Record<string, string> = {
    png: 'image/png',
    jpg: 'image/jpeg',
    jpeg: 'image/jpeg',
    gif: 'image/gif',
    webp: 'image/webp',
    avif: 'image/avif',
    heic: 'image/heic',
    mp4: 'video/mp4',
    m4v: 'video/mp4',
    mov: 'video/quicktime',
    webm: 'video/webm',
    mp3: 'audio/mpeg',
    ogg: 'audio/ogg',
    oga: 'audio/ogg',
    wav: 'audio/wav',
    m4a: 'audio/mp4',
    pdf: 'application/pdf',
    txt: 'text/plain',
    csv: 'text/csv'
  };
  const MIME_EXTENSION: Record<string, string> = {
    'image/png': 'png',
    'image/jpeg': 'jpg',
    'image/gif': 'gif',
    'image/webp': 'webp',
    'image/avif': 'avif',
    'video/mp4': 'mp4',
    'video/webm': 'webm',
    'video/quicktime': 'mov',
    'audio/mpeg': 'mp3',
    'audio/ogg': 'ogg',
    'audio/wav': 'wav',
    'audio/mp4': 'm4a',
    'audio/webm': 'webm'
  };

  function fileExtension(nameOrPath: string): string {
    const base = nameOrPath.split('/').pop() ?? nameOrPath;
    const dot = base.lastIndexOf('.');
    return dot > 0 && dot < base.length - 1 ? base.slice(dot + 1).toLowerCase() : '';
  }

  function inferAttachmentTypeFromUrl(rawUrl: string): TrackerAttachment['type'] {
    try {
      const parsed = new URL(rawUrl.trim());
      const ext = fileExtension(parsed.pathname);
      if (IMAGE_EXTENSIONS.has(ext)) return 'image';
      if (VIDEO_EXTENSIONS.has(ext)) return 'video';
      if (AUDIO_EXTENSIONS.has(ext)) return 'audio';
    } catch {
      // Ignore partial or invalid URLs while typing.
    }
    return 'file';
  }

  function inferContentType(file: File): string {
    if (file.type && file.type !== 'application/octet-stream') return file.type;
    return EXTENSION_MIME[fileExtension(file.name)] ?? 'application/octet-stream';
  }

  function normalizePastedFile(file: File): File {
    if (file.name.trim()) return file;
    const mime = file.type.split(';')[0].trim().toLowerCase();
    const ext = MIME_EXTENSION[mime] ?? '';
    const prefix = mime.startsWith('image/')
      ? 'pasted-image'
      : mime.startsWith('video/')
        ? 'pasted-video'
        : mime.startsWith('audio/')
          ? 'pasted-audio'
          : 'pasted-file';
    const filename = ext ? `${prefix}.${ext}` : prefix;
    return new File([file], filename, {
      type: file.type || 'application/octet-stream',
      lastModified: file.lastModified
    });
  }

  function clipboardFiles(event: ClipboardEvent): File[] {
    const data = event.clipboardData;
    if (!data) return [];
    const fromItems: File[] = [];
    for (const item of Array.from(data.items ?? [])) {
      if (item.kind === 'file') {
        const file = item.getAsFile();
        if (file) fromItems.push(file);
      }
    }
    const direct = Array.from(data.files ?? []);
    return fromItems.length > direct.length ? fromItems : direct;
  }

  function pendingUploadCount(fieldId: string): number {
    return uploadQueue
      .filter((entry) => entry.fieldId === fieldId)
      .reduce((count, entry) => count + entry.files.length, 0);
  }

  async function processUploadQueue() {
    if (uploading) return;
    uploading = true;
    const path = `/channels/${encodeURIComponent(channelRef)}/tracker/attachments`;
    let skippedDuplicate = false;
    try {
      while (uploadQueue.length > 0 && !controller.signal.aborted) {
        // Keep the active upload in the count when more files arrive mid-batch.
        const batch = uploadQueue[0];
        for (; batch.files.length; batch.files.shift()) {
          const original = batch.files[0];
          if (controller.signal.aborted) break;
          if (filesById(batch.fieldId).length >= 10) {
            error = 'Choose up to 10 attachments per field.';
            break;
          }
          activeUpload = { fieldId: batch.fieldId, filename: original.name, progress: 0 };
          const transfer = activeUpload;
          const fingerprint = await fileFingerprint(original);
          if (hasDuplicateInTask({ fingerprint })) {
            skippedDuplicate = true;
            continue;
          }
          let prepared: File;
          try {
            prepared = await prepareImageUpload(original);
          } catch (caught) {
            if (caught instanceof DOMException && caught.name === 'AbortError') continue;
            throw caught;
          }
          const file = await scrubImageMetadata(prepared);
          transfer.filename = file.name;
          const ticket = await api<UploadTicket>(`${path}/ticket`, {
            method: 'POST',
            signal: controller.signal,
            body: JSON.stringify({
              filename: file.name,
              content_type: inferContentType(file),
              size: file.size
            })
          });
          await uploadObject(
            ticket,
            file,
            (progress) => {
              transfer.progress = progress;
            },
            controller.signal
          );
          transfer.progress = 100;
          const attachment = await completeScannedMediaResource<
            Record<string, unknown>,
            TrackerAttachment & Record<string, unknown>
          >(
            () =>
              api(`${path}/commit`, {
                method: 'POST',
                signal: controller.signal,
                body: JSON.stringify({ attachment_id: `${ticket.id}@${ticket.origin_domain}` })
              }),
            (value): value is TrackerAttachment & Record<string, unknown> =>
              typeof value.id === 'string' &&
              typeof value.name === 'string' &&
              typeof value.type === 'string',
            { signal: controller.signal }
          );
          if (hasDuplicateInTask({ id: attachment.id, fingerprint })) {
            skippedDuplicate = true;
            continue;
          }
          if (attachment.id) attachmentFingerprints.set(attachment.id, fingerprint);
          values[batch.fieldId] = [...filesById(batch.fieldId), attachment];
        }
        uploadQueue.shift();
      }
      if (skippedDuplicate && !error) {
        error = 'That attachment is already on this task.';
      }
    } catch (caught) {
      uploadQueue.length = 0;
      if (!controller.signal.aborted)
        error = caught instanceof Error ? caught.message : 'Could not upload the file.';
    } finally {
      activeUpload = null;
      uploading = false;
    }
  }

  async function uploadFiles(field: TrackerField, selectedFiles: File[]) {
    if (!selectedFiles.length || disabled) return;
    if (files(field).length + pendingUploadCount(field.id) + selectedFiles.length > 10) {
      error = 'Choose up to 10 attachments per field.';
      return;
    }
    error = '';
    activeAttachmentFieldId = field.id;
    uploadQueue.push({ fieldId: field.id, files: selectedFiles });
    await processUploadQueue();
  }

  async function upload(field: TrackerField, input: HTMLInputElement) {
    const selectedFiles = Array.from(input.files ?? []);
    input.value = '';
    await uploadFiles(field, selectedFiles);
  }

  export function handlePaste(event: ClipboardEvent): boolean {
    if (disabled) return false;
    const pasted = clipboardFiles(event);
    if (!pasted.length) return false;
    const attachmentFields = fields.filter((field) => field.type === 'attachments');
    if (!attachmentFields.length) return false;
    const targetEl = event.target instanceof Element ? event.target : null;
    const closestFieldId =
      targetEl?.closest<HTMLElement>('[data-attachment-field-id]')?.dataset.attachmentFieldId ?? '';
    const targetField =
      attachmentFields.find((field) => field.id === closestFieldId) ??
      attachmentFields.find(
        (field) =>
          field.id === activeAttachmentFieldId &&
          files(field).length + pendingUploadCount(field.id) < 10
      ) ??
      attachmentFields.find((field) => files(field).length + pendingUploadCount(field.id) < 10) ??
      attachmentFields[0];
    event.preventDefault();
    void uploadFiles(targetField, pasted.map(normalizePastedFile));
    return true;
  }

  const ATTACHMENT_DRAG_MIME = 'application/x-kaede-tracker-attachment';

  function startAttachmentDrag(event: DragEvent, fieldId: string, index: number) {
    if (disabled || uploading) {
      event.preventDefault();
      return;
    }
    draggedAttachment = { fieldId, index };
    activeAttachmentFieldId = fieldId;
    if (event.dataTransfer) {
      const name = (event.currentTarget as HTMLElement).querySelector('strong');
      if (name) event.dataTransfer.setDragImage?.(name, 0, -12);
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData(ATTACHMENT_DRAG_MIME, 'move');
    }
  }

  function endAttachmentDrag() {
    draggedAttachment = null;
    snap = null;
    dropTargetFieldId = '';
  }

  function moveAttachment(
    sourceFieldId: string,
    sourceIndex: number,
    targetFieldId: string,
    targetIndex?: number
  ) {
    if (disabled || uploading) return;
    const sourceList = filesById(sourceFieldId);
    const moved = sourceList[sourceIndex];
    if (!moved) return;
    if (sourceFieldId === targetFieldId) {
      const next = [...sourceList];
      next.splice(sourceIndex, 1);
      // Snap points are gaps in the original list, before removing the source.
      const gap = targetIndex ?? sourceList.length;
      next.splice(gap > sourceIndex ? gap - 1 : gap, 0, moved);
      values[sourceFieldId] = next;
      error = '';
      return;
    }
    const targetList = filesById(targetFieldId);
    if (
      hasDuplicateAttachment(targetFieldId, {
        id: moved.id,
        url: moved.url,
        fingerprint: moved.id ? attachmentFingerprints.get(moved.id) : undefined
      })
    ) {
      error = 'That attachment is already in this field.';
      return;
    }
    if (targetList.length >= 10) {
      error = 'Choose up to 10 attachments per field.';
      return;
    }
    const nextSource = sourceList.filter((_, i) => i !== sourceIndex);
    const nextTarget = [...targetList];
    nextTarget.splice(targetIndex ?? nextTarget.length, 0, moved);
    values[sourceFieldId] = nextSource;
    values[targetFieldId] = nextTarget;
    activeAttachmentFieldId = targetFieldId;
    error = '';
  }

  function nearestSnap(event: DragEvent) {
    const zone = event.currentTarget as HTMLElement;
    const slots = Array.from(zone.querySelectorAll('.attachment-slot'), (el) =>
      el.getBoundingClientRect()
    );
    if (!slots.length) return null;
    const vertical = slots.length === 1 || slots[1].top !== slots[0].top;
    const { clientX: x, clientY: y } = event;
    const last = slots.length - 1;
    if (y < slots[0].top) return { slot: 0, after: false, vertical };
    if (y >= slots[last].bottom) return { slot: last, after: true, vertical };

    // Split the gaps between rows, then snap to a card edge within that row.
    // The last row may have fewer cards than the others.
    let slot = 0;
    for (let i = 1; i < slots.length; i++) {
      const prev = slots[i - 1];
      const next = slots[i];
      if (next.top !== prev.top) {
        if (y < (prev.bottom + next.top) / 2) break;
        slot = i;
      } else if (x >= (prev.right + next.left) / 2) {
        slot = i;
      }
    }
    const rect = slots[slot];
    const after = vertical ? y >= rect.top + rect.height / 2 : x >= rect.left + rect.width / 2;
    return { slot, after, vertical };
  }

  function handleFieldDragOver(event: DragEvent, fieldId: string) {
    if (disabled) return;
    const hasAttachment = Boolean(draggedAttachment);
    const hasFiles = Boolean(event.dataTransfer?.types?.includes('Files'));
    if (!hasAttachment && !hasFiles) return;
    event.preventDefault();
    if (event.dataTransfer) {
      event.dataTransfer.dropEffect = hasAttachment ? 'move' : 'copy';
    }
    dropTargetFieldId = fieldId;
    snap = hasAttachment ? nearestSnap(event) : null;
  }

  function handleFieldDragLeave(event: DragEvent, fieldId: string) {
    const current = event.currentTarget as HTMLElement;
    const related = event.relatedTarget as Node | null;
    if (dropTargetFieldId === fieldId && (!related || !current.contains(related))) {
      dropTargetFieldId = '';
      snap = null;
    }
  }

  function handleFieldDrop(event: DragEvent, field: TrackerField) {
    if (disabled) return;
    event.preventDefault();
    event.stopPropagation();
    // Only move entries dragged from this editor. A drop from another window
    // cannot identify a field or an attachment in the current task.
    const dragged = draggedAttachment;
    const point = dropTargetFieldId === field.id ? snap : null;
    endAttachmentDrag();
    if (dragged) {
      const targetIndex = point ? point.slot + Number(point.after) : undefined;
      moveAttachment(dragged.fieldId, dragged.index, field.id, targetIndex);
      return;
    }
    const droppedFiles = Array.from(event.dataTransfer?.files ?? []);
    if (droppedFiles.length) {
      void uploadFiles(field, droppedFiles.map(normalizePastedFile));
    }
  }

  let error = $state('');
  function handleLinkInput(field: TrackerField, value: string) {
    urls[field.id] = value;
    if (!value.trim()) {
      manualKinds[field.id] = false;
      kinds[field.id] = 'file';
      return;
    }
    if (!manualKinds[field.id]) {
      kinds[field.id] = inferAttachmentTypeFromUrl(value);
    }
  }
  function addFile(field: TrackerField) {
    if (disabled || uploading || files(field).length >= 10) return;
    try {
      const url = new URL(urls[field.id] ?? '');
      if (
        !['http:', 'https:'].includes(url.protocol) ||
        url.username ||
        url.password ||
        url.href.length > 2048
      )
        throw new Error();
      if (hasDuplicateInTask({ url: url.href })) {
        error = 'That attachment is already on this task.';
        return;
      }
      const resolvedType = manualKinds[field.id]
        ? (kinds[field.id] ?? 'file')
        : (kinds[field.id] ?? inferAttachmentTypeFromUrl(url.href));
      values[field.id] = [
        ...files(field),
        {
          name:
            names[field.id]?.trim() || url.pathname.split('/').pop()?.slice(0, 255) || 'Attachment',
          url: url.href,
          type: resolvedType
        }
      ];
      urls[field.id] = '';
      names[field.id] = '';
      kinds[field.id] = 'file';
      manualKinds[field.id] = false;
      error = '';
    } catch {
      error = 'Enter a valid http or https attachment link.';
    }
  }
</script>

{#if fields.length}
  <section aria-label="Custom task fields">
    {#each fields as field (field.id)}
      <div
        class:wide={['textarea', 'comments', 'attachments'].includes(field.type)}
        class="field"
        data-attachment-field-id={field.type === 'attachments' ? field.id : undefined}
      >
        {#if field.type === 'comments'}
          {@const thread = comments(field)}
          <span class="field-label">{field.name}</span>
          <div class="comments">
            {#each thread.saved as comment, i (i)}
              <article>
                <small
                  >{members.find((m) => entityRef(m.user) === comment.actor)?.user.username ??
                    comment.actor} · {new Date(comment.at).toLocaleString()}</small
                >
                <div>{comment.text}</div>
              </article>
            {:else}
              <small>No comments yet</small>
            {/each}
          </div>
          {#if !disabled}
            <textarea
              id={`field-${field.id}`}
              aria-label={`Add a comment to ${field.name}`}
              rows="2"
              maxlength="2000"
              placeholder="Add a comment when you save"
              value={thread.draft}
              oninput={(event) => {
                const draft = event.currentTarget.value;
                if (draft.trim()) values[field.id] = [...thread.saved, draft];
                else if (thread.saved.length) values[field.id] = thread.saved;
                else delete values[field.id];
              }}></textarea>
          {/if}
        {:else if field.type === 'users'}
          <span class="field-label" id={`field-${field.id}`}>{field.name}</span>
          <div role="group" aria-labelledby={`field-${field.id}`}>
            <GuildMemberPicker
              {guildRef}
              fallbackUsers={members.map((m) => m.user)}
              value={selected(field)}
              multiple
              maxValues={100}
              optional
              {disabled}
              placeholder="Choose people"
              filterUser={(user) =>
                canAssign || entityKey(user) === (currentUser ? entityKey(currentUser) : '')}
              onChange={(next) => {
                const old = selected(field);
                const own = currentUser ? entityKey(currentUser) : '';
                if (canAssign || old.filter((v) => v !== own).every((v) => next.includes(v)))
                  values[field.id] = next;
              }}
            />
          </div>
          {#if !canAssign && !disabled}<small
              >You can add or remove yourself. Assigning others requires permission.</small
            >{/if}
        {:else if field.type === 'channels'}
          <span class="field-label" id={`field-${field.id}`}>{field.name}</span>
          <div role="group" aria-labelledby={`field-${field.id}`}>
            <GuildMemberPicker
              staticOptions={channels.map((channel) => ({
                value: entityKey(channel),
                label: `#${channel.name}`,
                group: 'Channels'
              }))}
              value={selected(field)}
              multiple
              maxValues={100}
              optional
              {disabled}
              entityName="channels"
              placeholder="Choose channels"
              searchPlaceholder="Search channels"
              onChange={(next) => (values[field.id] = next)}
            />
          </div>
        {:else if field.type === 'multiselect'}
          <fieldset {disabled}>
            <legend>{field.name}</legend>
            {#each field.options as option (option)}<label class="checkbox"
                ><input
                  type="checkbox"
                  checked={selected(field).includes(option)}
                  onchange={(event) =>
                    (values[field.id] = event.currentTarget.checked
                      ? [...selected(field), option]
                      : selected(field).filter((v) => v !== option))}
                />{option}</label
              >{/each}
          </fieldset>
        {:else if field.type === 'attachments'}
          <div
            class="attachment-field-zone"
            class:drop-active={dropTargetFieldId === field.id}
            role="group"
            aria-label={field.name}
            onfocusin={() => (activeAttachmentFieldId = field.id)}
            onpointerdown={() => (activeAttachmentFieldId = field.id)}
            ondragover={(event) => handleFieldDragOver(event, field.id)}
            ondragleave={(event) => handleFieldDragLeave(event, field.id)}
            ondrop={(event) => handleFieldDrop(event, field)}
          >
            <div class="attachment-field-header">
              <span class="field-label">{field.name}</span>
              <span class="attachment-count">{files(field).length}/10</span>
            </div>
            {#if files(field).length}
              <div class="attachment-grid">
                {#each files(field) as attachment, i (attachment)}
                  {@const snapped = dropTargetFieldId === field.id && snap?.slot === i}
                  <div
                    class="attachment-slot"
                    class:snapped
                    class:after={snapped && snap?.after}
                    class:vertical={snapped && snap?.vertical}
                  >
                    <TaskTrackerAttachment
                      {attachment}
                      reportTarget={reportTarget(attachment)}
                      {channelRef}
                      disabled={disabled || uploading}
                      draggable={!disabled && !uploading}
                      dragging={draggedAttachment?.fieldId === field.id &&
                        draggedAttachment?.index === i}
                      onDragStart={(event) => startAttachmentDrag(event, field.id, i)}
                      onDragEnd={endAttachmentDrag}
                      onRemove={() =>
                        (values[field.id] = files(field).filter((_, index) => index !== i))}
                    />
                  </div>
                {/each}
              </div>
            {/if}
            {#if activeUpload?.fieldId === field.id}
              <UploadProgress progress={activeUpload.progress} filename={activeUpload.filename} />
            {/if}
            {#if !disabled && files(field).length < 10}
              <label class="upload" class:disabled={uploading}>
                <Icon name="upload" size={16} /> Upload files<input
                  type="file"
                  multiple
                  disabled={uploading}
                  onchange={(event) => void upload(field, event.currentTarget)}
                /></label
              >
              <small>Paste or drop files here. Drag attachments to move them.</small>
              <div class="attachment-inputs">
                <label
                  >File link<input
                    type="url"
                    value={urls[field.id] ?? ''}
                    oninput={(event) => handleLinkInput(field, event.currentTarget.value)}
                    placeholder="https://…"
                    maxlength="2048"
                  /></label
                >
                <label
                  >Name<input
                    bind:value={names[field.id]}
                    maxlength="255"
                    placeholder="Attachment name"
                  /></label
                >
                <label
                  >File type<select
                    value={kinds[field.id] ?? 'file'}
                    onchange={(event) => {
                      kinds[field.id] = event.currentTarget.value as TrackerAttachment['type'];
                      manualKinds[field.id] = true;
                    }}
                    ><option value="file">File</option><option value="image">Image</option><option
                      value="video">Video</option
                    ><option value="audio">Audio</option></select
                  ></label
                >
                <button
                  type="button"
                  onclick={() => addFile(field)}
                  disabled={uploading || !urls[field.id]?.trim()}>Attach link</button
                >
              </div>
            {/if}
          </div>
        {:else if field.type === 'checkbox'}
          <label class="checkbox"
            ><input
              type="checkbox"
              checked={values[field.id] === true}
              {disabled}
              onchange={(event) => (values[field.id] = event.currentTarget.checked)}
            />{field.name}</label
          >
        {:else}
          <label for={`field-${field.id}`}>{field.name}</label>
          {#if field.type === 'textarea'}
            <textarea
              id={`field-${field.id}`}
              rows="4"
              maxlength="10000"
              value={String(values[field.id] ?? '')}
              {disabled}
              oninput={(event) => (values[field.id] = event.currentTarget.value)}></textarea>
          {:else if field.type === 'select'}
            <select
              id={`field-${field.id}`}
              value={String(values[field.id] ?? '')}
              {disabled}
              onchange={(event) => (values[field.id] = event.currentTarget.value)}
              ><option value="">None</option>{#each field.options as option (option)}<option
                  value={option}>{option}</option
                >{/each}</select
            >
          {:else}
            <input
              id={`field-${field.id}`}
              type={field.type === 'number'
                ? 'number'
                : field.type === 'date'
                  ? 'date'
                  : field.type === 'url'
                    ? 'url'
                    : 'text'}
              value={String(values[field.id] ?? '')}
              step={field.type === 'number' ? 'any' : undefined}
              maxlength={field.type === 'url' ? 2048 : 500}
              {disabled}
              oninput={(event) =>
                (values[field.id] =
                  field.type === 'number'
                    ? event.currentTarget.value === ''
                      ? null
                      : event.currentTarget.valueAsNumber
                    : event.currentTarget.value)}
            />
          {/if}
        {/if}
      </div>
    {/each}
    {#if error}<p role="alert">{error}</p>{/if}
  </section>
{/if}

<style>
  section {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 1rem;
  }
  .field {
    min-width: 0;
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    align-content: start;
    gap: 0.45rem;
  }
  .comments {
    max-height: 16rem;
    overflow: auto;
    overflow-wrap: anywhere;
  }
  article {
    padding: 0.5rem 0;
    border-bottom: 1px solid var(--line);
  }
  article div {
    white-space: pre-wrap;
  }
  .wide {
    grid-column: 1 / -1;
  }
  label,
  .field-label {
    font-size: 0.75rem;
    font-weight: 700;
    color: var(--text-soft);
    overflow-wrap: anywhere;
  }
  input,
  textarea,
  select {
    width: 100%;
    min-height: 42px;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 0.6rem;
    background: var(--surface-subtle);
    color: var(--text);
    font: inherit;
    font-size: 0.8rem;
  }
  fieldset {
    min-width: 0;
    max-height: 180px;
    overflow: auto;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 0.5rem;
  }
  legend {
    padding: 0 0.35rem;
    font-size: var(--text-label);
    font-weight: var(--weight-semibold);
  }
  textarea {
    resize: vertical;
  }
  small {
    color: var(--text-muted);
    font-size: var(--text-sm);
    font-weight: var(--weight-regular);
    line-height: 1.45;
  }
  .checkbox {
    display: flex;
    align-items: center;
    gap: 0.5rem;
    min-height: 42px;
  }
  .checkbox input {
    width: 18px;
    min-height: 18px;
  }
  .attachment-field-zone {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.55rem;
    border: 1px solid var(--line-soft);
    border-radius: 10px;
    padding: 0.75rem;
    transition:
      border-color 120ms ease,
      background-color 120ms ease;
  }
  .attachment-field-zone.drop-active {
    border-color: var(--accent);
    background: color-mix(in srgb, var(--accent) 8%, transparent);
  }
  .attachment-field-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.5rem;
  }
  .attachment-count {
    color: var(--text-muted);
    font-size: 0.72rem;
    font-weight: 600;
  }
  .upload {
    display: inline-flex;
    justify-self: start;
    align-items: center;
    gap: 0.5rem;
    border: 1px solid var(--line);
    border-radius: 8px;
    background: var(--surface-raised);
    color: var(--text);
    padding: 0.5rem 0.8rem;
    min-height: 40px;
    cursor: pointer;
  }
  .upload input {
    position: absolute;
    width: 1px;
    height: 1px;
    min-height: 0;
    padding: 0;
    border: 0;
    clip-path: inset(50%);
  }
  .upload:focus-within {
    outline: 2px solid var(--focus);
    outline-offset: 2px;
  }
  .upload:not(.disabled):hover,
  button:not(:disabled):hover {
    background: var(--surface-hover);
  }
  .attachment-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
    gap: 0.6rem;
  }
  .attachment-slot {
    min-width: 0;
    position: relative;
  }
  .snapped::before {
    content: '';
    position: absolute;
    pointer-events: none;
    inset: 0 auto 0 calc(-0.3rem - 2px);
    width: 4px;
    border-radius: 4px;
    background: var(--accent);
    box-shadow: 0 0 6px var(--accent);
  }
  .snapped.after::before {
    left: calc(100% + 0.3rem - 2px);
  }
  .snapped.vertical::before {
    inset: calc(-0.3rem - 2px) 0 auto;
    width: auto;
    height: 4px;
  }
  .snapped.vertical.after::before {
    top: calc(100% + 0.3rem - 2px);
  }
  .attachment-inputs {
    display: grid;
    grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
    gap: 0.5rem;
    align-items: end;
  }
  .attachment-inputs label {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 0.3rem;
  }
  button {
    min-height: 42px;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 0.4rem 0.65rem;
    background: var(--surface-raised);
    color: var(--text);
    cursor: pointer;
    font: inherit;
    font-size: 0.75rem;
  }
  .upload.disabled,
  :disabled {
    opacity: 0.55;
    cursor: not-allowed;
  }
  @media (max-width: 620px) {
    section,
    .attachment-grid,
    .attachment-inputs {
      grid-template-columns: minmax(0, 1fr);
    }
  }
</style>
