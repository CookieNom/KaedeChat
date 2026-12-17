import { describe, expect, it } from 'vitest';
import {
  AUDIT_ACTION_OPTIONS,
  auditActionFilterValue,
  auditActionLabel,
  auditActorName,
  canViewGuildAuditLog,
  auditChangeDescription,
  auditChangeRows,
  auditFieldLabel,
  auditLogQueryString,
  auditRelativeTime,
  auditSummary,
  auditTargetName,
  canonicalAuditActorRef,
  parseAuditActionFilter,
  type AuditLogEntry
} from './audit';
import type { Guild } from './types';

const entry = {
  id: '9',
  guild_id: '1',
  guild_domain: 'chat.example',
  actor_id: '2',
  actor_domain: 'chat.example',
  action_type: 25,
  target_type: 'instance',
  target_ref: { domain: 'blocked.example' },
  reason: null,
  changes: [],
  created_at: '2026-08-26T00:00:00Z'
} satisfies AuditLogEntry;

describe('guild audit helpers', () => {
  it('shows only the changed channel settings and resolves visible names', () => {
    const guild = {
      origin_domain: 'chat.example',
      channels: [
        { id: '1', origin_domain: 'chat.example', name: 'general' },
        { id: '2', origin_domain: 'chat.example', name: 'Lobby' }
      ]
    } as Guild;
    const rows = auditChangeRows(
      {
        ...entry,
        target_type: 'channel_order',
        changes: [
          {
            key: '1@chat.example',
            old_value: { position: 3, parent_id: null, flags: 0 },
            new_value: { position: 2, parent_id: '2', flags: 0 }
          }
        ]
      },
      guild
    );
    expect(rows).toEqual([
      { label: '#general', description: 'Position: 3 → 2 • Category: None → Lobby' }
    ]);
  });

  it('disambiguates action codes by target type', () => {
    expect(auditActionLabel(entry)).toMatch(/instance.*ban/i);
    expect(auditActionLabel({ ...entry, target_type: 'member' })).toMatch(/member.*role.*updat/i);
  });

  it('renders a readable actor/action/target summary', () => {
    expect(auditSummary('Mika', entry, 'blocked.example')).toMatch(/Mika.*ban.*blocked\.example/i);
  });

  it('labels Discord-compatible scheduled-event audit actions', () => {
    const scheduledEvent = {
      ...entry,
      action_type: 100,
      target_type: 'scheduled_event'
    };
    expect(auditActionLabel(scheduledEvent)).toMatch(/scheduled.*event.*creat/i);
    expect(
      auditSummary('Mika', { ...scheduledEvent, action_type: 101 }, 'a scheduled event')
    ).toMatch(/Mika.*updat.*scheduled event/i);
  });

  it('covers the extended Discord-style moderation and resource actions', () => {
    expect(auditActionLabel({ action_type: 21, target_type: 'guild' })).toMatch(/member.*prun/i);
    expect(auditActionLabel({ action_type: 90, target_type: 'sticker' })).toMatch(
      /sticker.*creat/i
    );
    expect(auditActionLabel({ action_type: 110, target_type: 'thread' })).toMatch(/thread.*creat/i);
    expect(auditActionLabel({ action_type: 130, target_type: 'soundboard_sound' })).toMatch(
      /sound.*creat/i
    );
    expect(auditActionLabel({ action_type: 140, target_type: 'auto_mod_rule' })).toMatch(
      /automod.*rule.*creat/i
    );
    expect(auditActionLabel({ action_type: 192, target_type: 'voice_channel' })).toMatch(
      /voice.*channel.*status.*set/i
    );
  });

  it('shows the audit shortcut only to qualified owners, admins and audit viewers', () => {
    const user = { id: '7', origin_domain: 'remote.example' };
    const guild = { owner_id: '7', origin_domain: 'home.example', permissions: '0' } as Guild;
    expect(canViewGuildAuditLog(guild, user)).toBe(false);
    expect(canViewGuildAuditLog({ ...guild, owner_domain: user.origin_domain }, user)).toBe(true);
    expect(canViewGuildAuditLog({ ...guild, permissions: '128' }, user)).toBe(true);
    expect(canViewGuildAuditLog({ ...guild, permissions: '8' }, user)).toBe(true);
  });

  it('identifies a departed member without describing a self-kick', () => {
    const left = {
      ...entry,
      action_type: 1001,
      target_type: 'member',
      target_ref: { id: '2', origin_domain: entry.actor_domain, username: 'mika' }
    };
    const actor = auditActorName(left, []);
    expect(auditSummary(actor, left, 'mika')).toBe('@mika@chat.example left the server');
    expect(auditSummary(actor, { ...left, action_type: 1000 }, 'mika')).toBe(
      '@mika@chat.example joined the server'
    );
    expect(auditActionLabel({ ...left, action_type: 20 })).toBe('Member kicked');
  });

  it('keeps every action/target filter combination unique', () => {
    const keys = AUDIT_ACTION_OPTIONS.map(auditActionFilterValue);
    expect(new Set(keys).size).toBe(keys.length);
  });

  it('builds server-side actor, action, target, and pagination filters', () => {
    const selected = parseAuditActionFilter('140|auto_mod_rule');
    expect(selected).toEqual({ action_type: 140, target_type: 'auto_mod_rule' });

    const query = new URLSearchParams(
      auditLogQueryString({
        limit: 100,
        before: '999',
        userId: '2@chat.example',
        actionType: selected!.action_type,
        targetType: selected!.target_type
      })
    );
    expect(Object.fromEntries(query)).toEqual({
      limit: '100',
      before: '999',
      user_id: '2@chat.example',
      action_type: '140',
      target_type: 'auto_mod_rule'
    });
  });

  it('accepts canonical departed-actor references without accepting search text', () => {
    expect(canonicalAuditActorRef(' 7@REMOTE.Example ')).toBe('7@remote.example');
    expect(canonicalAuditActorRef('0@chat.example')).toBe('0@chat.example');
    expect(canonicalAuditActorRef('9223372036854775807@chat.example')).toBe(
      '9223372036854775807@chat.example'
    );
    expect(canonicalAuditActorRef('9223372036854775808@chat.example')).toBeNull();
    expect(canonicalAuditActorRef('Kaede')).toBeNull();
    expect(canonicalAuditActorRef('7@localhost')).toBeNull();
    expect(canonicalAuditActorRef('07@chat.example')).toBeNull();
  });

  it('rejects malformed action filter values', () => {
    expect(parseAuditActionFilter('')).toBeNull();
    expect(parseAuditActionFilter('thread')).toBeNull();
    expect(parseAuditActionFilter('-1|thread')).toBeNull();
  });

  it('renders named threads and requested resource targets clearly', () => {
    const guild = {
      id: '1',
      origin_domain: 'chat.example',
      name: 'Garden',
      description: null,
      icon_hash: null,
      owner_id: '2',
      permission_generation: '1',
      unavailable: false,
      channels: [],
      roles: [],
      emojis: [],
      stickers: []
    } satisfies Guild;
    expect(
      auditTargetName(
        { ...entry, action_type: 110, target_type: 'thread', target_ref: { name: 'roadmap' } },
        guild,
        []
      )
    ).toMatch(/thread.*roadmap/i);
    expect(
      auditTargetName(
        {
          ...entry,
          action_type: 130,
          target_type: 'soundboard_sound',
          target_ref: { name: 'Air horn' }
        },
        guild,
        []
      )
    ).toMatch(/sound.*Air horn/i);
    expect(
      auditTargetName(
        { ...entry, action_type: 21, target_type: 'guild', target_ref: null },
        guild,
        []
      )
    ).toMatch(/inactive.*member/i);
  });

  it('formats before/after and collection changes', () => {
    expect(auditChangeDescription({ key: 'name', old_value: 'old', new_value: 'new' })).toMatch(
      /old.+new/
    );
    expect(auditChangeDescription({ key: 'roles', added: ['1', '2'], removed: ['3'] })).toMatch(
      /add.*1.*2.*remov.*3/i
    );
    expect(
      auditChangeDescription({ key: 'roles', added: [{ id: '1', name: 'Moderators' }] })
    ).toMatch(/add.*Moderators/i);
    expect(auditChangeDescription({ key: 'enabled', old_value: false, new_value: true })).toMatch(
      /no.+yes/i
    );
    expect(
      auditChangeDescription({ key: 'message_count', new_value: 4, added: null, removed: null })
    ).toBe('4');
    expect(auditFieldLabel('rtc_region')).toMatch(/rtc.*region/i);
  });

  it('formats recent timestamps deterministically', () => {
    const now = new Date('2026-08-26T12:00:00Z');
    expect(auditRelativeTime('2026-08-26T11:58:00Z', now)).toMatch(/2.*minute.*ago/i);
    expect(auditRelativeTime('2026-08-25T12:00:00Z', now)).toMatch(/1.*day.*ago/i);
  });
});
