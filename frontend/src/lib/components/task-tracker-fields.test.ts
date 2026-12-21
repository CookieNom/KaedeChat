// @vitest-environment happy-dom
import { afterEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';

const mocks = vi.hoisted(() => ({
  api: vi.fn(),
  uploadObject: vi.fn(),
  scrubImageMetadata: vi.fn(async (file: File) => file)
}));

vi.mock('$lib/api/client', () => ({ api: mocks.api }));
vi.mock('$lib/media/uploads', () => ({ uploadObject: mocks.uploadObject }));
vi.mock('$lib/media/privacy-metadata', () => ({
  prepareImageUpload: async (file: File) => file,
  scrubImageMetadata: mocks.scrubImageMetadata
}));

import TaskTrackerAttachment from './TaskTrackerAttachment.svelte';
import TaskTrackerTaskDialog from './TaskTrackerTaskDialog.svelte';
import type { TrackerField, TrackerLane, TrackerTask } from '$lib/task-tracker/types';
import type { UserSummary } from '$lib/chat/types';

let component: ReturnType<typeof mount>;
afterEach(async () => {
  if (component) await unmount(component);
  document.body.replaceChildren();
  mocks.api.mockReset();
  mocks.uploadObject.mockReset();
  mocks.scrubImageMetadata.mockClear();
});
const lane: TrackerLane = {
  id: '2',
  origin_domain: 'example.test',
  channel_id: '1',
  channel_domain: 'example.test',
  name: 'Planned',
  kind: 'planned',
  color: 0,
  completed: false,
  position: 0,
  task_count: 0,
  version: '1'
};
const fields: TrackerField[] = [
  { id: 'size', name: 'Size', type: 'select', options: ['Small', 'Large'] },
  { id: 'estimate', name: 'Estimate', type: 'number', options: [] },
  { id: 'notes', name: 'Notes', type: 'textarea', options: [] },
  { id: 'labels', name: 'Labels', type: 'multiselect', options: ['Design', 'Engineering'] },
  { id: 'discussion', name: 'Discussion', type: 'comments', options: [] },
  { id: 'files', name: 'Files', type: 'attachments', options: [] }
];
it('saves typed custom values with a new task and keeps multiline text', () => {
  const onSave = vi.fn();
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: { fields, initialLane: lane, lanes: [lane], members: [], onSave, onClose: vi.fn() }
  });
  flushSync();
  function enter(selector: string, value: string, event = 'input') {
    const input = document.querySelector<HTMLInputElement>(selector)!;
    input.value = value;
    input.dispatchEvent(new Event(event, { bubbles: true }));
    flushSync();
  }
  enter('input[maxlength="200"]', 'Ship it');
  enter('#field-discussion', 'Ready for review');
  enter('#field-size', 'Large', 'change');
  enter('#field-estimate', '2.5');
  enter('#field-notes', 'First line\nSecond line');
  (document.querySelector('fieldset input') as HTMLInputElement).click();
  flushSync();
  document
    .querySelector('form')!
    .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      title: 'Ship it',
      custom_values: {
        discussion: ['Ready for review'],
        size: 'Large',
        estimate: 2.5,
        notes: 'First line\nSecond line',
        labels: ['Design']
      }
    }),
    lane
  );
});

it('keeps custom values uneditable in read-only details', () => {
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields,
      initialLane: lane,
      lanes: [lane],
      members: [],
      readOnly: true,
      onSave: vi.fn(),
      onClose: vi.fn()
    }
  });
  flushSync();
  expect((document.querySelector('#field-size') as HTMLSelectElement).disabled).toBe(true);
  expect((document.querySelector('#field-notes') as HTMLTextAreaElement).disabled).toBe(true);
  expect(document.querySelector('input[type=file]')).toBeNull();
});

const creator: UserSummary = {
  id: '7',
  origin_domain: 'example.test',
  username: 'alice',
  display_name: 'Alice Dev',
  avatar_hash: null,
  handle: 'alice@example.test'
};

const existingTask: TrackerTask = {
  id: '10',
  origin_domain: 'example.test',
  channel_id: '1',
  channel_domain: 'example.test',
  lane_id: '2',
  lane_domain: 'example.test',
  number: '1',
  key: 'TASK-1',
  title: 'Investigate audio',
  description: null,
  priority: 'medium',
  position: 0,
  due_at: null,
  completed_at: null,
  creator,
  assignee: null,
  version: '1',
  custom_values: {}
};

it('shows an immutable reporter field for both new and existing tasks', async () => {
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields,
      initialLane: lane,
      lanes: [lane],
      members: [],
      currentUser: creator,
      onSave: vi.fn(),
      onClose: vi.fn()
    }
  });
  flushSync();
  const newReporter = document.querySelector('[data-testid="task-reporter-field"]')!;
  expect(newReporter.textContent).toContain('Alice Dev');
  expect(newReporter.textContent).toContain('@alice');
  expect(newReporter.querySelector('input, select, button')).toBeNull();

  await unmount(component);
  document.body.replaceChildren();

  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields,
      task: existingTask,
      initialLane: lane,
      lanes: [lane],
      members: [],
      currentUser: {
        id: '8',
        origin_domain: 'example.test',
        username: 'bob',
        display_name: 'Bob',
        avatar_hash: null,
        handle: 'bob@example.test'
      },
      onSave: vi.fn(),
      onClose: vi.fn()
    }
  });
  flushSync();
  const existingReporter = document.querySelector('[data-testid="task-reporter-field"]')!;
  expect(existingReporter.textContent).toContain('Alice Dev');
  expect(existingReporter.textContent).not.toContain('Bob');
  expect(existingReporter.querySelector('input, select, button')).toBeNull();
});

it('auto-detects image, video, and audio link types and previews audio attachments', async () => {
  const onSave = vi.fn();
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields,
      initialLane: lane,
      lanes: [lane],
      members: [],
      currentUser: creator,
      onSave,
      onClose: vi.fn()
    }
  });
  flushSync();

  const titleInput = document.querySelector<HTMLInputElement>('input[maxlength="200"]')!;
  titleInput.value = 'Media links';
  titleInput.dispatchEvent(new Event('input', { bubbles: true }));

  const urlInput = document.querySelector<HTMLInputElement>(
    '.attachment-inputs input[type="url"]'
  )!;
  const previewSelect = document.querySelector<HTMLSelectElement>('.attachment-inputs select')!;
  const attachButton = document.querySelector<HTMLButtonElement>('.attachment-inputs button')!;

  const enterUrl = (href: string) => {
    urlInput.value = href;
    urlInput.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
  };

  enterUrl('https://cdn.example.test/screen.png');
  expect(previewSelect.value).toBe('image');
  attachButton.click();
  flushSync();

  // Images auto-display inline without a Preview button.
  expect(document.querySelector('.attachment img')?.getAttribute('src')).toBe(
    'https://cdn.example.test/screen.png'
  );
  expect(
    Array.from(document.querySelectorAll<HTMLButtonElement>('.attachment button')).some(
      (btn) => btn.textContent?.trim() === 'Preview'
    )
  ).toBe(false);

  enterUrl('https://cdn.example.test/repro.mp4');
  expect(previewSelect.value).toBe('video');
  attachButton.click();
  flushSync();
  expect(document.querySelector('.attachment video[controls]')?.getAttribute('src')).toBe(
    'https://cdn.example.test/repro.mp4'
  );

  enterUrl('https://cdn.example.test/voice-note.mp3');
  expect(previewSelect.value).toBe('audio');
  attachButton.click();
  flushSync();
  expect(document.querySelector('.attachment audio[controls]')?.getAttribute('src')).toBe(
    'https://cdn.example.test/voice-note.mp3'
  );

  expect(
    Array.from(document.querySelectorAll<HTMLButtonElement>('.attachment button')).some((btn) =>
      /preview/i.test(btn.textContent ?? '')
    )
  ).toBe(false);

  document
    .querySelector('form')!
    .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      custom_values: {
        files: [
          { name: 'screen.png', url: 'https://cdn.example.test/screen.png', type: 'image' },
          { name: 'repro.mp4', url: 'https://cdn.example.test/repro.mp4', type: 'video' },
          { name: 'voice-note.mp3', url: 'https://cdn.example.test/voice-note.mp3', type: 'audio' }
        ]
      }
    }),
    lane
  );
});

it('uploads multiple pasted images sequentially via window Ctrl+V and auto-displays previews', async () => {
  const onSave = vi.fn();
  mocks.uploadObject.mockResolvedValue(undefined);
  mocks.api.mockImplementation(async (path: string, init?: { body?: string }) => {
    const body = init?.body ? JSON.parse(init.body) : {};
    if (path.endsWith('/ticket')) {
      const id = body.filename === 'second.png' ? '502' : '501';
      return { id, origin_domain: 'example.test', upload_url: `https://upload.test/${id}` };
    }
    if (path.endsWith('/commit')) {
      return body.attachment_id === '502@example.test'
        ? { id: '502@example.test', name: 'second.png', type: 'image' }
        : { id: '501@example.test', name: 'pasted-image.png', type: 'image' };
    }
    if (path.endsWith('/read')) {
      return { url: `https://cdn.example.test/${encodeURIComponent(body.attachment_id)}.png` };
    }
    throw new Error(`Unexpected api call: ${path}`);
  });

  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields,
      initialLane: lane,
      lanes: [lane],
      members: [],
      currentUser: creator,
      onSave,
      onClose: vi.fn()
    }
  });
  flushSync();

  const dispatchPaste = (file: File, target: EventTarget = window) => {
    const pasteEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent;
    Object.defineProperty(pasteEvent, 'clipboardData', {
      value: { files: [file], items: [] }
    });
    target.dispatchEvent(pasteEvent);
    return pasteEvent;
  };

  const outside = document.body.appendChild(document.createElement('input'));
  const unrelated = dispatchPaste(new File(['private'], 'secret.txt'), outside);
  expect(unrelated.defaultPrevented).toBe(false);
  const firstPaste = dispatchPaste(
    new File([new Uint8Array([1, 2, 3])], '', { type: 'image/png' })
  );
  const secondPaste = dispatchPaste(
    new File([new Uint8Array([4, 5, 6])], 'second.png', { type: '' })
  );

  expect(firstPaste.defaultPrevented).toBe(true);
  expect(secondPaste.defaultPrevented).toBe(true);

  await vi.waitFor(() => {
    flushSync();
    expect(document.querySelectorAll('.attachment img')).toHaveLength(2);
  });

  const renderedSrcs = Array.from(
    document.querySelectorAll<HTMLImageElement>('.attachment img')
  ).map((img) => img.getAttribute('src'));
  expect(renderedSrcs).toEqual([
    'https://cdn.example.test/501%40example.test.png',
    'https://cdn.example.test/502%40example.test.png'
  ]);
  document.querySelectorAll<HTMLImageElement>('.attachment img')[1].click();
  flushSync();
  expect(document.querySelector('.media-viewer img')?.getAttribute('src')).toBe(renderedSrcs[1]);
  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
  flushSync();
  expect(document.querySelector('.media-viewer')).toBeNull();
  expect(document.body.textContent).not.toContain('Discard & close');
  expect(document.querySelector('.task-dialog')).toBeTruthy();
  expect(mocks.uploadObject).toHaveBeenCalledTimes(2);
});

it('saves the snapped order when dragging forward into a gap between cards', () => {
  const onSave = vi.fn();
  const files = ['a', 'b', 'c'].map((name) => ({
    name,
    url: `https://example.test/${name}`,
    type: 'file' as const
  }));
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields,
      task: { ...existingTask, custom_values: { files } },
      initialLane: lane,
      lanes: [lane],
      members: [],
      currentUser: creator,
      onSave,
      onClose: vi.fn()
    }
  });
  flushSync();
  const grid = document.querySelector('.attachment-grid')!;
  const slots = grid.querySelectorAll('.attachment-slot');
  slots.forEach((el, i) => {
    vi.spyOn(el, 'getBoundingClientRect').mockReturnValue(new DOMRect(0, i * 110, 200, 100));
  });
  slots[0].querySelector('.attachment')!.dispatchEvent(new Event('dragstart', { bubbles: true }));
  grid.dispatchEvent(new MouseEvent('dragover', { bubbles: true, clientX: 80, clientY: 212 }));
  flushSync();
  expect(grid.querySelector('.snapped.after')).toBe(slots[1]);
  grid.dispatchEvent(new Event('drop', { bubbles: true }));
  flushSync();
  expect(grid.querySelector('.snapped')).toBeNull();
  document
    .querySelector('form')!
    .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({ custom_values: { files: [files[1], files[0], files[2]] } }),
    lane
  );
});

it('drags an image attachment between multiple attachment fields', () => {
  const onSave = vi.fn();
  const multiFields: TrackerField[] = [
    { id: 'before', name: 'Before', type: 'attachments', options: [] },
    { id: 'after', name: 'After', type: 'attachments', options: [] }
  ];
  const taskWithAttachments: TrackerTask = {
    ...existingTask,
    custom_values: {
      before: [{ name: 'bug.png', url: 'https://cdn.example.test/bug.png', type: 'image' }],
      after: []
    }
  };
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields: multiFields,
      task: taskWithAttachments,
      initialLane: lane,
      lanes: [lane],
      members: [],
      currentUser: creator,
      onSave,
      onClose: vi.fn()
    }
  });
  flushSync();

  const beforeField = document.querySelector<HTMLElement>('[data-attachment-field-id="before"]')!;
  const afterZone = document.querySelector<HTMLElement>(
    '[data-attachment-field-id="after"] .attachment-field-zone'
  )!;
  const attachmentEl = beforeField.querySelector<HTMLElement>('.attachment')!;

  const dragData = new Map<string, string>();
  const dataTransfer = {
    effectAllowed: '',
    dropEffect: '',
    types: ['application/x-kaede-tracker-attachment'],
    files: [],
    setData: (type: string, value: string) => dragData.set(type, value),
    getData: (type: string) => dragData.get(type) ?? ''
  };

  dragData.set(
    'application/x-kaede-tracker-attachment',
    JSON.stringify({ fieldId: 'before', index: 0 })
  );
  const foreignDrop = new Event('drop', { bubbles: true, cancelable: true });
  Object.defineProperty(foreignDrop, 'dataTransfer', { value: dataTransfer });
  afterZone.dispatchEvent(foreignDrop);
  flushSync();
  expect(beforeField.querySelector('.attachment')).toBe(attachmentEl);

  const dragStart = new Event('dragstart', { bubbles: true, cancelable: true });
  Object.defineProperty(dragStart, 'dataTransfer', { value: dataTransfer });
  attachmentEl.dispatchEvent(dragStart);
  flushSync();

  const dragOver = new Event('dragover', { bubbles: true, cancelable: true });
  Object.defineProperty(dragOver, 'dataTransfer', { value: dataTransfer });
  afterZone.dispatchEvent(dragOver);
  expect(dragOver.defaultPrevented).toBe(true);

  const drop = new Event('drop', { bubbles: true, cancelable: true });
  Object.defineProperty(drop, 'dataTransfer', { value: dataTransfer });
  afterZone.dispatchEvent(drop);
  flushSync();

  expect(beforeField.querySelectorAll('.attachment')).toHaveLength(0);
  expect(afterZone.querySelector('.attachment img')?.getAttribute('src')).toBe(
    'https://cdn.example.test/bug.png'
  );
  expect(afterZone.textContent).toContain('cdn.example.test');
  expect(
    Array.from(afterZone.querySelectorAll<HTMLButtonElement>('.attachment button')).some((btn) =>
      /preview/i.test(btn.textContent ?? '')
    )
  ).toBe(false);

  document
    .querySelector('form')!
    .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      custom_values: {
        before: [],
        after: [{ name: 'bug.png', url: 'https://cdn.example.test/bug.png', type: 'image' }]
      }
    }),
    lane
  );
});

it('blocks duplicate pasted images and duplicate links across attachment fields on the same task', async () => {
  const multiFields: TrackerField[] = [
    { id: 'before', name: 'Before', type: 'attachments', options: [] },
    { id: 'after', name: 'After', type: 'attachments', options: [] }
  ];
  mocks.uploadObject.mockResolvedValue(undefined);
  mocks.api.mockImplementation(async (path: string) => {
    if (path.endsWith('/ticket')) {
      return { id: '601', origin_domain: 'example.test', upload_url: 'https://upload.test/601' };
    }
    if (path.endsWith('/commit')) {
      return { id: '601@example.test', name: 'same.png', type: 'image' };
    }
    if (path.endsWith('/read')) {
      return { url: 'https://cdn.example.test/601.png' };
    }
    throw new Error(`Unexpected api call: ${path}`);
  });

  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields: multiFields,
      initialLane: lane,
      lanes: [lane],
      members: [],
      currentUser: creator,
      onSave: vi.fn(),
      onClose: vi.fn()
    }
  });
  flushSync();

  const dispatchPaste = (target: EventTarget, bytes: number[]) => {
    const file = new File([new Uint8Array(bytes)], 'same.png', { type: 'image/png' });
    const event = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent;
    Object.defineProperty(event, 'clipboardData', {
      value: { files: [file], items: [] }
    });
    target.dispatchEvent(event);
  };

  dispatchPaste(window, [9, 8, 7]);
  await vi.waitFor(() => {
    flushSync();
    expect(document.querySelectorAll('.attachment')).toHaveLength(1);
  });

  // Pasting the exact same image into the second attachment field is blocked.
  const afterZone = document.querySelector<HTMLElement>(
    '[data-attachment-field-id="after"] .attachment-field-zone'
  )!;
  dispatchPaste(afterZone, [9, 8, 7]);
  await vi.waitFor(() => {
    flushSync();
    expect(document.querySelector('[role="alert"]')?.textContent).toContain(
      'That attachment is already on this task.'
    );
  });
  expect(document.querySelectorAll('.attachment')).toHaveLength(1);
  expect(mocks.uploadObject).toHaveBeenCalledOnce();

  // Attaching the same URL in two different attachment fields is blocked.
  const beforeUrl = document.querySelector<HTMLInputElement>(
    '[data-attachment-field-id="before"] input[type="url"]'
  )!;
  const beforeBtn = document.querySelector<HTMLButtonElement>(
    '[data-attachment-field-id="before"] .attachment-inputs button'
  )!;
  beforeUrl.value = 'https://cdn.example.test/shared.png';
  beforeUrl.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  beforeBtn.click();
  flushSync();
  expect(document.querySelectorAll('.attachment')).toHaveLength(2);

  const afterUrl = document.querySelector<HTMLInputElement>(
    '[data-attachment-field-id="after"] input[type="url"]'
  )!;
  const afterBtn = document.querySelector<HTMLButtonElement>(
    '[data-attachment-field-id="after"] .attachment-inputs button'
  )!;
  afterUrl.value = 'https://cdn.example.test/shared.png';
  afterUrl.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  afterBtn.click();
  flushSync();
  expect(document.querySelectorAll('.attachment')).toHaveLength(2);
});

it('retries failed files and refreshes their signed links before expiry', async () => {
  mocks.api
    .mockRejectedValueOnce(new Error('File unavailable'))
    .mockResolvedValueOnce({ url: 'https://cdn.example.test/notes.pdf' });
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields,
      initialLane: lane,
      lanes: [lane],
      members: [],
      onSave: vi.fn(),
      onClose: vi.fn(),
      readOnly: true,
      task: {
        ...existingTask,
        custom_values: { files: [{ id: '52@example.test', name: 'notes.pdf', type: 'file' }] }
      }
    }
  });
  await vi.waitFor(() => expect(document.querySelector('.attachment [role="alert"]')).toBeTruthy());
  const actions = document.querySelectorAll<HTMLButtonElement>('.attachment button');
  expect(actions[0].textContent?.trim()).toBe('Retry');
  expect(document.body.textContent).not.toContain('Report attachment');
  flushSync(() => actions[1].click());
  expect(document.querySelector('[role=menuitem]')?.textContent).toContain('Report attachment');
  flushSync(() => window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' })));
  vi.useFakeTimers();
  try {
    mocks.api.mockResolvedValueOnce({ url: 'https://cdn.example.test/renewed.pdf' });
    actions[0].click();
    await vi.advanceTimersByTimeAsync(0);
    const href = () => document.querySelector('.attachment a')?.getAttribute('href');
    expect(href()).toBe('https://cdn.example.test/notes.pdf');
    await vi.advanceTimersByTimeAsync(60_000);
    expect(href()).toBe('https://cdn.example.test/renewed.pdf');
  } finally {
    vi.useRealTimers();
  }
});

it('refreshes stale links after sleep without interrupting the preview and retries broken media once', async () => {
  vi.useFakeTimers();
  try {
    mocks.api
      .mockResolvedValueOnce({ url: 'https://cdn.example.test/initial.jpg' })
      .mockRejectedValueOnce(new Error('Offline'))
      .mockResolvedValueOnce({ url: 'https://cdn.example.test/retry.jpg' });
    component = mount(TaskTrackerAttachment, {
      target: document.body,
      props: {
        attachment: { id: '51@example.test', name: 'screen.jpg', type: 'image' },
        channelRef: '1@example.test',
        disabled: true,
        onRemove: vi.fn()
      }
    });
    await vi.advanceTimersByTimeAsync(0);
    const image = document.querySelector('.attachment img')!;
    expect(image.getAttribute('src')).toContain('initial.jpg');
    vi.setSystemTime(Date.now() + 90_000);
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(document.querySelector('.attachment a')).toBeNull();
    expect(image.isConnected).toBe(true);
    image.dispatchEvent(new Event('error'));
    await vi.advanceTimersByTimeAsync(0);
    const retried = document.querySelector('.attachment img')!;
    expect(retried.getAttribute('src')).toContain('retry.jpg');
    expect(document.querySelector('.attachment [role="alert"]')).toBeNull();
    retried.dispatchEvent(new Event('error'));
    await vi.advanceTimersByTimeAsync(0);
    expect(document.querySelector('.attachment [role="alert"]')?.textContent).toContain(
      'Could not load'
    );
    expect(mocks.api).toHaveBeenCalledTimes(3);
  } finally {
    vi.useRealTimers();
  }
});

it('lets a read-only viewer report a task once while submission is pending', async () => {
  const onClose = vi.fn();
  const pending = Promise.withResolvers<{ id: string }>();
  mocks.api.mockReturnValueOnce(pending.promise);
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      task: existingTask,
      initialLane: lane,
      lanes: [lane],
      members: [],
      readOnly: true,
      onSave: vi.fn(),
      onClose
    }
  });
  flushSync();
  expect(document.body.textContent).not.toContain('Report Task');
  flushSync(() =>
    document.querySelector<HTMLButtonElement>('.task-dialog header [aria-haspopup=menu]')!.click()
  );
  const report = Array.from(document.querySelectorAll<HTMLButtonElement>('[role=menuitem]')).find(
    (button) => button.textContent?.trim() === 'Report Task'
  )!;
  flushSync(() => report.click());
  const submit = document.querySelector<HTMLButtonElement>('dialog button[type="submit"]')!;
  flushSync(() => submit.click());
  expect(submit.disabled).toBe(true);
  window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', cancelable: true }));
  expect(onClose).not.toHaveBeenCalled();
  submit.click();
  expect(mocks.api).toHaveBeenCalledOnce();
  expect(JSON.parse(mocks.api.mock.calls[0][1].body)).toMatchObject({
    target_type: 'task',
    target_ref: '10@example.test'
  });
  pending.resolve({ id: '21' });
  await vi.waitFor(() => expect(document.body.textContent).toContain('Report submitted.'));
});

it('reports a saved image from read-only details without sharing its signed URL', async () => {
  const onSave = vi.fn();
  mocks.api
    .mockResolvedValueOnce({ url: 'https://cdn.example.test/image?secret' })
    .mockResolvedValueOnce({ id: '21' });
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      fields,
      initialLane: lane,
      lanes: [lane],
      members: [],
      onSave,
      onClose: vi.fn(),
      readOnly: true,
      guildRef: '9@example.test',
      task: {
        ...existingTask,
        custom_values: { files: [{ id: '51@example.test', name: 'screen.png', type: 'image' }] }
      }
    }
  });
  await vi.waitFor(() => expect(document.querySelector('.attachment img')).toBeTruthy());
  const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true });
  document.querySelector('.attachment img')!.dispatchEvent(event);
  flushSync();
  expect(event.defaultPrevented).toBe(true);
  const items = Array.from(document.querySelectorAll<HTMLButtonElement>('[role="menuitem"]'));
  expect(items.map((item) => item.textContent?.trim())).toEqual(['Copy Image', 'Report Image']);
  items[1].click();
  flushSync();
  document.querySelector<HTMLButtonElement>('dialog button[type="submit"]')!.click();
  await vi.waitFor(() => expect(document.body.textContent).toContain('Report submitted.'));
  const [path, init] = mocks.api.mock.calls[1];
  expect(path).toBe('/reports');
  expect(JSON.parse(init.body)).toMatchObject({
    target_type: 'task',
    target_ref: '10@example.test',
    description: expect.stringMatching(/10@example.test.*51@example.test/)
  });
  expect(init.body).not.toContain('secret');
  expect(onSave).not.toHaveBeenCalled();
});

it('copies a task image on desktop without reading pixels from the signed preview', async () => {
  const invoke = vi.fn().mockResolvedValue(new Uint8Array([1, 2, 3]).buffer);
  const png = new Blob(['converted'], { type: 'image/png' });
  const write = vi.fn(async ([item]: { data: Record<string, Promise<Blob>> }[]) => {
    expect(await item.data['image/png']).toBe(png);
  });
  vi.stubGlobal('__TAURI__', { core: { invoke } });
  vi.stubGlobal('navigator', { clipboard: { write } });
  vi.stubGlobal(
    'ClipboardItem',
    class {
      constructor(readonly data: Record<string, Promise<Blob>>) {}
    }
  );
  vi.stubGlobal(
    'createImageBitmap',
    vi.fn().mockResolvedValue({ width: 2, height: 2, close: vi.fn() })
  );
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
    drawImage: vi.fn()
  } as unknown as CanvasRenderingContext2D);
  vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation((callback) => callback(png));
  try {
    mocks.api.mockResolvedValueOnce({ url: 'https://cdn.example.test/image?secret' });
    component = mount(TaskTrackerAttachment, {
      target: document.body,
      props: {
        attachment: { id: '51@example.test', name: 'screen.jpg', type: 'image' },
        channelRef: '1@example.test',
        disabled: true,
        onRemove: vi.fn()
      }
    });
    await vi.waitFor(() => expect(document.querySelector('.attachment img')).toBeTruthy());
    document
      .querySelector('.attachment img')!
      .dispatchEvent(new MouseEvent('contextmenu', { bubbles: true }));
    flushSync();
    document.querySelector<HTMLButtonElement>('[role="menuitem"]')!.click();
    await vi.waitFor(() => expect(document.body.textContent).toContain('Image copied.'));
    expect(invoke).toHaveBeenCalledWith('native_tracker_image', {
      channelRef: '1@example.test',
      attachmentId: '51@example.test'
    });
    expect(write).toHaveBeenCalledOnce();
  } finally {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  }
});

it('renders Markdown and toggles a comment reaction without submitting the draft', async () => {
  const comment = {
    actor: '5@example.test',
    at: '2026-12-19T08:00:00Z',
    text: '**Ready**',
    reactions: { '👍': ['5@example.test'] }
  };
  const saveComments = vi.fn(async () => [
    { ...comment, reactions: { '👍': ['5@example.test', '7@example.test'] } }
  ]);
  const onSave = vi.fn();
  component = mount(TaskTrackerTaskDialog, {
    target: document.body,
    props: {
      task: { ...existingTask, custom_values: { discussion: [comment] } },
      fields,
      initialLane: lane,
      lanes: [lane],
      members: [],
      currentUser: creator,
      saveComments,
      onSave,
      onClose: vi.fn()
    }
  });
  flushSync();
  expect(document.querySelector('article .message-markdown strong')?.textContent).toBe('Ready');
  const input = document.querySelector<HTMLTextAreaElement>('#field-discussion')!;
  input.value = 'Draft';
  input.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  const chip = document.querySelector<HTMLButtonElement>('article button[aria-pressed]')!;
  chip.click();
  await vi.waitFor(() => expect(chip.getAttribute('aria-pressed')).toBe('true'));
  expect(saveComments).toHaveBeenCalledWith('discussion', [
    { ...comment, reactions: { '👍': ['5@example.test', '7@example.test'] } }
  ]);
  expect(input.value).toBe('Draft');
  expect(onSave).not.toHaveBeenCalled();
});
