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
vi.mock('$lib/media/privacy-metadata', () => ({ scrubImageMetadata: mocks.scrubImageMetadata }));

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

  enterUrl('https://cdn.example.test/repro.mp4');
  expect(previewSelect.value).toBe('video');
  attachButton.click();
  flushSync();

  enterUrl('https://cdn.example.test/voice-note.mp3');
  expect(previewSelect.value).toBe('audio');
  attachButton.click();
  flushSync();

  const previewButtons = Array.from(
    document.querySelectorAll<HTMLButtonElement>('.attachment button')
  ).filter((btn) => btn.textContent?.trim() === 'Preview');
  previewButtons[2].click();
  await Promise.resolve();
  flushSync();
  expect(document.querySelector('.attachment audio[controls]')).not.toBeNull();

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

it('uploads pasted images and audio files into custom field attachments via Ctrl+V', async () => {
  const onSave = vi.fn();
  mocks.uploadObject.mockResolvedValue(undefined);
  mocks.api
    .mockResolvedValueOnce({
      id: '501',
      origin_domain: 'example.test',
      upload_url: 'https://upload.test/1'
    })
    .mockResolvedValueOnce({ id: '501@example.test', name: 'pasted-image.png', type: 'image' })
    .mockResolvedValueOnce({
      id: '502',
      origin_domain: 'example.test',
      upload_url: 'https://upload.test/2'
    })
    .mockResolvedValueOnce({ id: '502@example.test', name: 'clip.mp3', type: 'audio' });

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

  const dialog = document.querySelector<HTMLElement>('.task-dialog')!;
  const pastedImage = new File([new Uint8Array([1, 2, 3])], '', { type: 'image/png' });
  const pastedAudio = new File([new Uint8Array([4, 5, 6])], 'clip.mp3', { type: '' });
  const pasteEvent = new Event('paste', { bubbles: true, cancelable: true }) as ClipboardEvent;
  Object.defineProperty(pasteEvent, 'clipboardData', {
    value: { files: [pastedImage, pastedAudio], items: [] }
  });
  dialog.dispatchEvent(pasteEvent);

  expect(pasteEvent.defaultPrevented).toBe(true);
  await vi.waitFor(() => {
    flushSync();
    expect(document.querySelectorAll('.attachment')).toHaveLength(2);
  });

  expect(mocks.api).toHaveBeenNthCalledWith(
    1,
    '/channels/1%40example.test/tracker/attachments/ticket',
    expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({
        filename: 'pasted-image.png',
        content_type: 'image/png',
        size: 3
      })
    })
  );
  expect(mocks.api).toHaveBeenNthCalledWith(
    3,
    '/channels/1%40example.test/tracker/attachments/ticket',
    expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({
        filename: 'clip.mp3',
        content_type: 'audio/mpeg',
        size: 3
      })
    })
  );
});
