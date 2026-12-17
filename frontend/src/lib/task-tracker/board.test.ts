import { describe, expect, it } from 'vitest';
import type { TrackerBoard, TrackerLane, TrackerTask } from './types';
import {
  filterTrackerTasks,
  defaultTrackerFilters,
  sortTrackerTasks,
  moveLaneInBoard,
  moveTaskInBoard,
  orderedTrackerLanes,
  TrackerPermission,
  trackerHasPermission,
  trackerTaskBelongsToUser,
  trackerCanChangeAssignee,
  trackerTaskEditMode,
  trackerColor,
  trackerDispatchRequiresRefresh,
  trackerDispatchTargetsChannel,
  trackerDropPosition,
  trackerLaneDropPosition,
  trackerTasksForLane
} from './board';

const domain = 'chat.example';

function lane(id: string, position: number): TrackerLane {
  return {
    id,
    origin_domain: domain,
    channel_id: '10',
    channel_domain: domain,
    name: `Lane ${id}`,
    color: 0x22c55e,
    kind: 'custom',
    completed: false,
    position,
    task_count: 0,
    version: '1'
  };
}

function task(id: string, target: TrackerLane, position: number): TrackerTask {
  return {
    id,
    origin_domain: domain,
    channel_id: '10',
    channel_domain: domain,
    lane_id: target.id,
    lane_domain: target.origin_domain,
    number: id,
    key: `LOU-${id}`,
    title: `Task ${id}`,
    description: id === '2' ? 'Calendar integration' : null,
    priority: id === '1' ? 'high' : 'medium',
    position,
    due_at: null,
    completed_at: null,
    creator: {
      id: '50',
      origin_domain: domain,
      username: 'creator',
      display_name: 'Creator',
      avatar_hash: null,
      handle: `creator@${domain}`
    },
    assignee:
      id === '2'
        ? {
            id: '60',
            origin_domain: domain,
            username: 'mio',
            display_name: 'Mio',
            avatar_hash: null,
            handle: `mio@${domain}`
          }
        : null,
    version: '1'
  };
}

function board(): TrackerBoard {
  const backlog = lane('20', 1);
  const planned = lane('30', 0);
  return {
    channel_id: '10',
    channel_domain: domain,
    key_prefix: 'LOU',
    next_task_number: '3',
    version: '1',
    permissions: '0',
    lanes: [backlog, planned],
    tasks: [task('2', backlog, 0), task('1', planned, 0)]
  };
}

describe('task tracker board helpers', () => {
  it('orders lanes and tasks by stable positions', () => {
    const value = board();
    expect(orderedTrackerLanes(value).map((item) => item.id)).toEqual(['30', '20']);
    value.tasks.unshift(task('3', value.lanes[0], 1));
    expect(trackerTasksForLane(value, value.lanes[0]).map((item) => item.id)).toEqual(['2', '3']);
  });

  it('filters by searchable task and assignee fields', () => {
    const value = board();
    expect(
      filterTrackerTasks(value.tasks, {
        ...defaultTrackerFilters,
        query: 'calendar'
      }).map((item) => item.id)
    ).toEqual(['2']);
    for (const filter of [
      { query: 'mio' },
      { priority: 'medium' as const },
      { assignee: '60@chat.example' }
    ]) {
      expect(
        filterTrackerTasks(value.tasks, {
          ...defaultTrackerFilters,
          ...filter
        }).map((item) => item.id)
      ).toEqual(['2']);
    }
  });

  it('combines federated creator, priority, unassigned and overdue without completed tasks', () => {
    const now = new Date(2026, 3, 2, 12).getTime();
    const urgent: TrackerTask = {
      ...board().tasks[1],
      priority: 'urgent',
      due_at: new Date(now - 1).toISOString()
    };
    const tasks = [
      urgent,
      { ...urgent, completed_at: urgent.due_at },
      { ...urgent, creator: { ...urgent.creator, origin_domain: 'other.example' } },
      { ...urgent, due_at: new Date(now).toISOString() },
      ...board().tasks
    ];
    expect(
      filterTrackerTasks(
        tasks,
        {
          ...defaultTrackerFilters,
          creator: '50@chat.example',
          assignee: 'unassigned',
          priority: 'urgent',
          due: 'overdue'
        },
        now
      )
    ).toEqual([urgent]);
    expect(
      filterTrackerTasks(
        tasks,
        { ...defaultTrackerFilters, due: 'today', status: 'completed' },
        now
      )
    ).toEqual([tasks[1]]);
  });

  it('keeps manual order for ties, undated tasks last and precise task numbers', () => {
    const [a, b] = board().tasks;
    const tasks: TrackerTask[] = [
      { ...a, position: 1, number: '9007199254740993' },
      { ...a, position: 0, number: '9007199254740992', due_at: '2026-04-02T00:00:00Z' },
      { ...b, priority: 'urgent', due_at: '2026-04-01T12:00:00Z' }
    ];
    expect(sortTrackerTasks(tasks, 'urgent')).toEqual([tasks[2], tasks[1], tasks[0]]);
    expect(sortTrackerTasks(tasks, 'latest')).toEqual([tasks[1], tasks[2], tasks[0]]);
    expect(sortTrackerTasks(tasks, 'newest')).toEqual(tasks);
    expect(tasks[0].position).toBe(1);
  });

  it('optimistically moves a task and normalizes destination positions and counts', () => {
    const value = board();
    const destination = value.lanes[0];
    value.lanes[1].task_count = 1;
    const moved = moveTaskInBoard(value, '1@chat.example', destination, 0);
    expect(trackerTasksForLane(moved, destination).map((item) => item.id)).toEqual(['1', '2']);
    expect(trackerTasksForLane(moved, destination).map((item) => item.position)).toEqual([0, 1]);
    expect(moved.lanes.find((item) => item.id === destination.id)?.task_count).toBe(2);
    expect(moved.lanes.find((item) => item.id === value.lanes[1].id)?.task_count).toBe(0);
  });

  it('normalizes same-lane drag boundaries after removing the dragged task', () => {
    const value = board();
    const planned = value.lanes[1];
    const first = value.tasks[1];
    const second = { ...task('3', planned, 1), id: '3', number: '3' };
    const plannedTasks = [first, second];
    expect(trackerDropPosition(first, planned, plannedTasks, 1)).toBeNull();
    expect(trackerDropPosition(first, planned, plannedTasks, 2)).toBe(1);
    expect(trackerDropPosition(first, value.lanes[0], [value.tasks[0]], 1)).toBe(1);
  });

  it('normalizes lane drag boundaries and optimistically reorders lanes', () => {
    const value = board();
    const lanes = orderedTrackerLanes(value);
    expect(trackerLaneDropPosition(lanes[0], lanes, 0)).toBeNull();
    expect(trackerLaneDropPosition(lanes[0], lanes, 1)).toBeNull();
    expect(trackerLaneDropPosition(lanes[0], lanes, 2)).toBe(1);
    expect(trackerLaneDropPosition(lanes[1], lanes, 0)).toBe(0);
    const reordered = moveLaneInBoard(value, `${lanes[1].id}@${domain}`, 0);
    expect(orderedTrackerLanes(reordered).map((item) => item.id)).toEqual([
      lanes[1].id,
      lanes[0].id
    ]);
    expect(orderedTrackerLanes(reordered).map((item) => item.position)).toEqual([0, 1]);
  });

  it('matches tracker gateway envelopes to the open composite channel ref', () => {
    expect(
      trackerDispatchTargetsChannel(
        {
          t: 'TRACKER_TASK_UPDATE',
          d: { task: { channel_id: '10', channel_domain: 'other.example' } }
        },
        '10',
        domain
      )
    ).toBe(false);
    expect(
      trackerDispatchTargetsChannel(
        {
          t: 'TRACKER_TASK_UPDATE',
          d: { task: { channel_id: '10', channel_domain: domain } }
        },
        '10',
        domain
      )
    ).toBe(true);
    expect(
      trackerDispatchTargetsChannel(
        {
          t: 'CHANNEL_PERMISSION_UPDATE',
          d: { channel_id: '10', channel_domain: domain, permissions: '1024' }
        },
        '10',
        domain
      )
    ).toBe(true);
    expect(
      trackerDispatchTargetsChannel(
        { t: 'MESSAGE_CREATE', d: { channel_id: '10', channel_domain: domain } },
        '10',
        domain
      )
    ).toBe(false);
  });

  it('refreshes an open board after a fresh gateway session but not a resumed one', () => {
    expect(
      trackerDispatchRequiresRefresh({ t: 'READY', d: { session_id: 'fresh' } }, '10', domain)
    ).toBe(true);
    expect(trackerDispatchRequiresRefresh({ t: 'RESUMED', d: {} }, '10', domain)).toBe(false);
    expect(
      trackerDispatchRequiresRefresh(
        {
          t: 'TRACKER_TASK_UPDATE',
          d: { task: { channel_id: '10', channel_domain: domain } }
        },
        '10',
        domain
      )
    ).toBe(true);
  });

  it('formats server colors as bounded CSS values', () => {
    expect(trackerColor(0x00aaff)).toBe('#00aaff');
    expect(trackerColor(Number.NaN)).toMatch(/^#[0-9a-f]{6}$/i);
    expect(trackerColor(0xffffff + 1)).toBe('#ffffff');
  });

  it('fails closed on malformed permission masks and honors administrator access', () => {
    const value = board();
    expect(trackerHasPermission(value, TrackerPermission.CREATE_TASKS)).toBe(false);
    expect(
      trackerHasPermission(
        { ...value, permissions: TrackerPermission.CREATE_TASKS.toString() },
        TrackerPermission.CREATE_TASKS
      )
    ).toBe(true);
    expect(
      trackerHasPermission(
        { ...value, permissions: TrackerPermission.ADMINISTRATOR.toString() },
        TrackerPermission.MANAGE_TRACKER
      )
    ).toBe(true);
    expect(trackerHasPermission({ ...value, permissions: 'invalid' }, 1n)).toBe(false);
  });

  it('treats both creators and assignees as owners for own-task permissions', () => {
    const value = board();
    expect(trackerTaskBelongsToUser(value.tasks[0], { id: '60', origin_domain: domain })).toBe(
      true
    );
    expect(trackerTaskBelongsToUser(value.tasks[0], { id: '50', origin_domain: domain })).toBe(
      true
    );
    expect(
      trackerTaskBelongsToUser(value.tasks[0], { id: '50', origin_domain: 'other.example' })
    ).toBe(false);
  });

  it('keeps assignment-only access editable without exposing task details', () => {
    expect(trackerTaskEditMode(true, false)).toBe('details');
    expect(trackerTaskEditMode(false, true)).toBe('assignment');
    expect(trackerTaskEditMode(false, false)).toBe('read-only');
  });

  it('allows self-service claiming and unassigning without assignment moderation', () => {
    const value = board();
    const currentUser = { id: '60', origin_domain: domain };
    expect(trackerCanChangeAssignee({ assignee: null }, currentUser, false)).toBe(true);
    expect(trackerCanChangeAssignee(value.tasks[0], currentUser, false)).toBe(true);
    expect(
      trackerCanChangeAssignee(value.tasks[0], { id: '70', origin_domain: domain }, false)
    ).toBe(false);
    expect(
      trackerCanChangeAssignee(value.tasks[0], { id: '70', origin_domain: domain }, true)
    ).toBe(true);
  });
});
