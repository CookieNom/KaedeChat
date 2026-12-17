// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, mount, tick, unmount } from 'svelte';
import { updateTrackerTask } from '$lib/task-tracker/client';
import type { Channel, UserSummary } from '$lib/chat/types';
import type { TrackerBoard, TrackerLane, TrackerTask } from '$lib/task-tracker/types';
import { TrackerPermission } from '$lib/task-tracker/board';

const {
  fetchTrackerMock,
  updateTrackerLaneMock,
  deleteTrackerLaneMock,
  deleteTrackerTaskMock,
  moveTrackerTaskMock
} = vi.hoisted(() => ({
  fetchTrackerMock: vi.fn(),
  updateTrackerLaneMock: vi.fn(),
  deleteTrackerLaneMock: vi.fn(),
  deleteTrackerTaskMock: vi.fn(),
  moveTrackerTaskMock: vi.fn()
}));

vi.mock('$lib/task-tracker/client', () => ({
  fetchTracker: fetchTrackerMock,
  createTrackerLane: vi.fn(),
  createTrackerTask: vi.fn(),
  updateTracker: vi.fn(),
  updateTrackerLane: updateTrackerLaneMock,
  updateTrackerTask: vi.fn(),
  moveTrackerLane: vi.fn(),
  moveTrackerTask: moveTrackerTaskMock,
  deleteTrackerLane: deleteTrackerLaneMock,
  deleteTrackerTask: deleteTrackerTaskMock
}));

vi.mock('$lib/gateway/runtime.svelte', () => ({
  authenticatedGateway: {
    client: new EventTarget()
  }
}));

import TaskTrackerView from './TaskTrackerView.svelte';

const channel: Channel = {
  id: '100',
  origin_domain: 'example.test',
  guild_id: '10',
  guild_domain: 'example.test',
  type: 17,
  name: 'Tasks',
  topic: null,
  position: 0,
  parent_id: null,
  parent_domain: null,
  rate_limit_per_user: 0,
  last_message_id: null,
  last_message_domain: null
};

function makeBoard(): TrackerBoard {
  const backlog: TrackerLane = {
    id: 'lane-1',
    origin_domain: 'example.test',
    channel_id: '100',
    channel_domain: 'example.test',
    name: 'Backlog',
    kind: 'backlog',
    color: 0x3b82f6,
    position: 0,
    completed: false,
    task_count: 1,
    version: '1'
  };
  const planned: TrackerLane = {
    id: 'lane-2',
    origin_domain: 'example.test',
    channel_id: '100',
    channel_domain: 'example.test',
    name: 'Planned',
    kind: 'planned',
    color: 0xf59e0b,
    position: 1,
    completed: false,
    task_count: 0,
    version: '1'
  };
  const task: TrackerTask = {
    id: 'task-1',
    origin_domain: 'example.test',
    channel_id: '100',
    channel_domain: 'example.test',
    lane_id: 'lane-1',
    lane_domain: 'example.test',
    number: '1',
    key: 'TASK-1',
    title: 'Ship context menus',
    description: null,
    priority: 'high',
    position: 0,
    creator: {
      id: 'u-1',
      origin_domain: 'example.test',
      handle: 'alice@example.test',
      username: 'alice',
      display_name: 'Alice',
      avatar_hash: null
    },
    assignee: null,
    due_at: null,
    completed_at: null,
    version: '1'
  };
  const allPermissions =
    TrackerPermission.CREATE_TASKS |
    TrackerPermission.EDIT_OWN_TASKS |
    TrackerPermission.MANAGE_TASKS |
    TrackerPermission.ASSIGN_TASKS |
    TrackerPermission.MANAGE_TRACKER;
  return {
    channel_id: '100',
    channel_domain: 'example.test',
    key_prefix: 'TASK',
    next_task_number: '2',
    version: '1',
    permissions: String(allPermissions),
    lanes: [backlog, planned],
    tasks: [task],
    custom_fields: []
  };
}

let component: ReturnType<typeof mount> | undefined;

beforeEach(() => {
  vi.clearAllMocks();
  fetchTrackerMock.mockResolvedValue(makeBoard());
  updateTrackerLaneMock.mockResolvedValue(undefined);
  deleteTrackerLaneMock.mockResolvedValue(undefined);
  deleteTrackerTaskMock.mockResolvedValue(undefined);
  moveTrackerTaskMock.mockResolvedValue(undefined);
});

afterEach(async () => {
  if (component) await unmount(component);
  component = undefined;
  document.body.replaceChildren();
});

async function mountBoard(currentUser?: UserSummary) {
  component = mount(TaskTrackerView, {
    target: document.body,
    props: { channel, currentUser }
  });
  await tick();
  await Promise.resolve();
  await tick();
  flushSync();
}

function select(selector: string, value: string) {
  const control = document.querySelector<HTMLSelectElement>(selector)!;
  // happy-dom does not match the selected option with :checked.
  vi.spyOn(control, 'querySelector').mockImplementation(
    () => control.options[control.selectedIndex]
  );
  control.value = value;
  control.dispatchEvent(new Event('change', { bubbles: true }));
  flushSync();
}

it('lets a member claim an unassigned task without editing or reassigning other members’ tasks', async () => {
  const board = makeBoard();
  const task = board.tasks[0];
  board.permissions = '0';
  board.tasks.push({
    ...task,
    id: 'task-2',
    key: 'TASK-2',
    assignee: { ...task.creator, id: 'u-2' }
  });
  fetchTrackerMock.mockResolvedValue(board);
  await mountBoard(task.creator);

  const [unassigned, taken] = document.querySelectorAll<HTMLButtonElement>('.task-assignee');
  expect(taken.disabled).toBe(true);
  unassigned.click();
  flushSync();
  const picker = document.querySelector('dialog')!;
  expect(picker.querySelector('input')).toBeNull();
  const claim = picker.querySelector<HTMLButtonElement>('button.primary')!;
  expect(claim.textContent).toContain('Assign to me');
  claim.click();
  flushSync();
  expect(updateTrackerTask).toHaveBeenCalledWith(channel, task, {
    assignee_id: 'u-1@example.test'
  });
  expect(document.querySelector('dialog')).toBeNull();
});

it('moves a task to another status while the board is sorted', async () => {
  const board = makeBoard();
  fetchTrackerMock.mockResolvedValue(board);
  await mountBoard();
  select('.task-sort', 'urgent');

  const move = document.querySelector<HTMLSelectElement>('.task-move-controls select')!;
  expect(Array.from(move.options, (option) => option.text)).toEqual(['Move to…', 'Planned']);
  expect(move.value).toBe('');
  move.selectedIndex = 1;
  move.dispatchEvent(new Event('change', { bubbles: true }));
  expect(moveTrackerTaskMock).toHaveBeenCalledWith(channel, board.tasks[0], board.lanes[1], 0);
});

it('sorts within a status and clears combined filters without changing board order', async () => {
  const board = makeBoard();
  const task = board.tasks[0];
  board.tasks.push({
    ...task,
    id: 'task-2',
    key: 'TASK-2',
    position: 1,
    priority: 'urgent',
    creator: { ...task.creator, origin_domain: 'other.test', handle: 'alice@other.test' }
  });
  board.lanes[0].task_count = 2;
  fetchTrackerMock.mockResolvedValue(board);
  await mountBoard();
  const keys = () =>
    Array.from(
      document.querySelectorAll('.tracker-task'),
      (row) => row.textContent?.match(/TASK-\d/)?.[0]
    );
  select('.task-sort', 'urgent');
  expect(keys()).toEqual(['TASK-2', 'TASK-1']);
  expect(document.querySelector('[aria-label="Move TASK-2 down"]')).toBeNull();
  document.querySelector<HTMLButtonElement>('.tracker-toolbar button')!.click();
  flushSync();
  select('.filter-fields select', 'urgent');
  expect(keys()).toEqual(['TASK-2']);
  select('.filter-fields label:nth-child(2) select', 'u-1@example.test');
  expect(keys()).toEqual([]);
  document.querySelector<HTMLButtonElement>('.compact-state button')!.click();
  flushSync();
  expect(keys()).toEqual(['TASK-2', 'TASK-1']);
  select('.task-sort', 'manual');
  expect(keys()).toEqual(['TASK-1', 'TASK-2']);
  expect(moveTrackerTaskMock).not.toHaveBeenCalled();
});

describe('TaskTrackerView context menus', () => {
  it('opens a status context menu to edit and delete statuses while enforcing non-empty status guards', async () => {
    await mountBoard();

    const lanes = document.querySelectorAll<HTMLElement>('.tracker-lane');
    expect(lanes.length).toBe(2);

    // Right-click Backlog (has 1 task -> delete disabled with explanation)
    const backlogEvent = new MouseEvent('contextmenu', {
      bubbles: true,
      cancelable: true,
      clientX: 120,
      clientY: 140
    });
    lanes[0].dispatchEvent(backlogEvent);
    flushSync();
    expect(backlogEvent.defaultPrevented).toBe(true);

    const menu = document.querySelector<HTMLElement>('[role="menu"]')!;
    expect(menu).not.toBeNull();
    const deleteItem = Array.from(
      menu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')
    ).find((item) => item.textContent?.includes('Delete Status'))!;
    expect(deleteItem.disabled).toBe(true);
    expect(deleteItem.textContent).toContain('Move or delete every task first');

    // Click Edit Status -> opens quick status edit modal and saves
    const editItem = Array.from(menu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')).find(
      (item) => item.textContent?.includes('Edit Status')
    )!;
    editItem.click();
    flushSync();

    const dialog = document.querySelector<HTMLElement>('[role="dialog"]')!;
    expect(dialog).not.toBeNull();
    const nameInput = dialog.querySelector<HTMLInputElement>('input[maxlength="100"]')!;
    nameInput.value = 'Triage';
    nameInput.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();

    const form = dialog.querySelector<HTMLFormElement>('form')!;
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
    await vi.waitFor(() => {
      expect(document.querySelector('[role="dialog"]')).toBeNull();
    });
    expect(updateTrackerLaneMock).toHaveBeenCalledWith(
      channel,
      expect.objectContaining({ id: 'lane-1', name: 'Backlog' }),
      expect.objectContaining({ name: 'Triage', color: 0x3b82f6, completed: false })
    );

    // Right-click Planned (empty -> delete enabled)
    const plannedEvent = new MouseEvent('contextmenu', {
      bubbles: true,
      cancelable: true,
      clientX: 140,
      clientY: 240
    });
    lanes[1].dispatchEvent(plannedEvent);
    flushSync();

    const plannedMenu = document.querySelector<HTMLElement>('[role="menu"]')!;
    const deletePlanned = Array.from(
      plannedMenu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')
    ).find((item) => item.textContent?.includes('Delete Status'))!;
    expect(deletePlanned.disabled).toBe(false);
    deletePlanned.click();
    flushSync();

    const confirmDialog = document.querySelector<HTMLElement>('[role="alertdialog"]')!;
    expect(confirmDialog).not.toBeNull();
    const confirmBtn = confirmDialog.querySelector<HTMLButtonElement>('button.danger')!;
    confirmBtn.click();
    await tick();
    await Promise.resolve();
    expect(deleteTrackerLaneMock).toHaveBeenCalledWith(
      channel,
      expect.objectContaining({ id: 'lane-2', name: 'Planned' })
    );
  });

  it('lets creators reorder other members’ tasks without changing their status', async () => {
    const board = makeBoard();
    board.permissions = String(TrackerPermission.CREATE_TASKS);
    board.tasks.push({ ...board.tasks[0], id: 'task-2', key: 'TASK-2', position: 1 });
    board.lanes[0].task_count = 2;
    fetchTrackerMock.mockResolvedValue(board);
    await mountBoard();

    expect(document.querySelectorAll('.task-summary .drag-grip')).toHaveLength(2);
    expect(document.querySelector('.task-move-controls select')).toBeNull();
    document
      .querySelector('.tracker-task')!
      .dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
    flushSync();
    const menu = document.querySelector<HTMLElement>('[role="menu"]')!;
    expect(menu.textContent).not.toMatch(/Edit Task|Delete Task|Planned/);
    const items = Array.from(menu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]'));
    expect(items.find((item) => item.textContent?.includes('Move Up'))?.disabled).toBe(true);
    items.find((item) => item.textContent?.includes('Move Down'))!.click();
    await tick();
    expect(moveTrackerTaskMock).toHaveBeenCalledWith(channel, board.tasks[0], board.lanes[0], 1);
  });

  it('opens a task context menu to edit, move, or delete a task without opening the status menu', async () => {
    await mountBoard();

    const taskEl = document.querySelector<HTMLElement>('.tracker-task')!;
    expect(taskEl).not.toBeNull();

    const event = new MouseEvent('contextmenu', {
      bubbles: true,
      cancelable: true,
      clientX: 200,
      clientY: 200
    });
    taskEl.dispatchEvent(event);
    flushSync();
    expect(event.defaultPrevented).toBe(true);

    const menu = document.querySelector<HTMLElement>('[role="menu"]')!;
    expect(menu.getAttribute('aria-label')).toBe('TASK-1 task menu');
    const items = Array.from(menu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]'));
    expect(items.some((item) => item.textContent?.includes('Edit Task'))).toBe(true);
    expect(items.some((item) => item.textContent?.includes('Planned'))).toBe(true);

    const deleteItem = items.find((item) => item.textContent?.includes('Delete Task'))!;
    deleteItem.click();
    flushSync();

    const confirmDialog = document.querySelector<HTMLElement>('[role="alertdialog"]')!;
    expect(confirmDialog).not.toBeNull();
    confirmDialog.querySelector<HTMLButtonElement>('button.danger')!.click();
    await tick();
    await Promise.resolve();
    expect(deleteTrackerTaskMock).toHaveBeenCalledWith(
      channel,
      expect.objectContaining({ id: 'task-1', key: 'TASK-1' })
    );
  });

  it('opens a board context menu when right-clicking outside lanes and tasks', async () => {
    await mountBoard();

    const boardEl = document.querySelector<HTMLElement>('.task-tracker')!;
    const event = new MouseEvent('contextmenu', {
      bubbles: true,
      cancelable: true,
      clientX: 40,
      clientY: 40
    });
    boardEl.dispatchEvent(event);
    flushSync();
    expect(event.defaultPrevented).toBe(true);

    const menu = document.querySelector<HTMLElement>('[role="menu"]')!;
    expect(menu.getAttribute('aria-label')).toBe('Task board menu');
    const labels = Array.from(menu.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')).map(
      (item) => item.textContent?.trim()
    );
    expect(labels).toContain('Create Task');
    expect(labels).toContain('Add Status');
    expect(labels).toContain('Refresh Board');
  });
});
