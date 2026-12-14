import { api } from '$lib/api/client';
import { entityKey, sameEntity, type FederatedIdentity } from '$lib/chat/refs';
import type { Relationship, UserSummary } from '$lib/chat/types';
import { chatEntities } from '$lib/stores/entities.svelte';
import { SvelteDate, SvelteSet } from 'svelte/reactivity';

const mutatingRelationshipKeys = new SvelteSet<string>();

export function isRelationshipMutating(user: FederatedIdentity | null | undefined): boolean {
  return Boolean(user && mutatingRelationshipKeys.has(entityKey(user)));
}

export type RelationshipAction = 'add' | 'accept' | 'remove' | 'block' | 'unblock';

// A row, profile, and DM menu can all be open for the same person. Serialize
// their actions and apply only the affected relationship to the live store.
export async function changeRelationship(
  user: UserSummary,
  action: RelationshipAction
): Promise<Relationship[] | null> {
  const key = entityKey(user);
  if (mutatingRelationshipKeys.has(key)) return null;
  const actorKey = chatEntities.currentUser ? entityKey(chatEntities.currentUser) : null;
  const path = `/users/@me/relationships/${encodeURIComponent(key)}`;
  mutatingRelationshipKeys.add(key);
  try {
    let updated: Relationship | undefined;
    if (action === 'add') {
      updated = await api<Relationship>('/users/@me/relationships', {
        method: 'POST',
        body: JSON.stringify({ handle: `@${user.handle.replace(/^@/, '')}` })
      });
    } else if (action === 'accept') {
      updated = await api<Relationship>(path, { method: 'PUT' });
    } else if (action === 'remove') {
      await api(path, { method: 'DELETE' });
    } else {
      await api(`${path}/block`, { method: action === 'block' ? 'PUT' : 'DELETE' });
    }
    const currentActorKey = chatEntities.currentUser ? entityKey(chatEntities.currentUser) : null;
    if (actorKey !== currentActorKey) return null;
    const current = chatEntities.relationships.get(key);
    if (action === 'block') {
      const now = new SvelteDate().toISOString();
      chatEntities.relationships.upsert({
        type: 'blocked',
        user,
        created_at: now,
        updated_at: now
      });
    } else if (action === 'unblock') {
      if (current?.type === 'blocked') chatEntities.relationships.remove(key);
    } else if (current?.type !== 'blocked') {
      if (action === 'remove') chatEntities.relationships.remove(key);
      else if (updated && sameEntity(updated.user, user))
        chatEntities.relationships.upsert(updated);
      else throw new Error('Unexpected relationship response');
    }
    return [...chatEntities.relationships.values];
  } finally {
    mutatingRelationshipKeys.delete(key);
  }
}

export function contextMenuAnchorFromEvent(event: MouseEvent): {
  x: number;
  y: number;
  trigger: HTMLElement | null;
} {
  const trigger = event.currentTarget instanceof HTMLElement ? event.currentTarget : null;
  if (event.clientX === 0 && event.clientY === 0 && trigger) {
    const bounds = trigger.getBoundingClientRect();
    return {
      x: Math.round(bounds.left + Math.min(bounds.width, 32)),
      y: Math.round(bounds.top + Math.min(bounds.height, 24)),
      trigger
    };
  }
  return {
    x: event.clientX,
    y: event.clientY,
    trigger
  };
}
