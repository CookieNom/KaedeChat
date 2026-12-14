import { api } from '$lib/api/client';
import { entityKey, sameEntity, type FederatedIdentity } from '$lib/chat/refs';
import type { Relationship, UserSummary } from '$lib/chat/types';
import RelationshipConfirmation from '$lib/components/RelationshipConfirmation.svelte';
import { chatEntities } from '$lib/stores/entities.svelte';
import { mount, unmount } from 'svelte';
import { SvelteDate, SvelteSet } from 'svelte/reactivity';

const mutatingRelationshipKeys = new SvelteSet<string>();

export function isRelationshipMutating(user: FederatedIdentity | null | undefined): boolean {
  return Boolean(user && mutatingRelationshipKeys.has(entityKey(user)));
}

export type RelationshipAction =
  | 'add'
  | 'accept'
  | 'dismiss-request'
  | 'remove'
  | 'block'
  | 'unblock';

// The menu that started the action can unmount as soon as the item is selected.
function confirmRelationshipChange(user: UserSummary, action: 'block' | 'remove') {
  return new Promise<boolean>((resolve) => {
    const dialog = mount(RelationshipConfirmation, {
      target: document.body,
      props: {
        user,
        action,
        onClose(confirmed) {
          void unmount(dialog);
          resolve(confirmed);
        }
      }
    });
  });
}

function currentActorKey() {
  return chatEntities.currentUser ? entityKey(chatEntities.currentUser) : null;
}

// A row, profile, and DM menu can all be open for the same person. Serialize
// their actions and apply only the affected relationship to the live store.
export async function changeRelationship(
  user: UserSummary,
  action: RelationshipAction
): Promise<Relationship[] | null> {
  const key = entityKey(user);
  if (mutatingRelationshipKeys.has(key)) return null;
  const actorKey = currentActorKey();
  const path = `/users/@me/relationships/${encodeURIComponent(key)}`;
  mutatingRelationshipKeys.add(key);
  try {
    if (action === 'block' || action === 'remove') {
      const previousType = chatEntities.relationships.get(key)?.type;
      if (!(await confirmRelationshipChange(user, action))) return null;
      if (
        currentActorKey() !== actorKey ||
        chatEntities.relationships.get(key)?.type !== previousType
      )
        return null;
    }
    const removing = action === 'remove' || action === 'dismiss-request';
    let updated: Relationship | undefined;
    if (action === 'add') {
      updated = await api<Relationship>('/users/@me/relationships', {
        method: 'POST',
        body: JSON.stringify({ handle: `@${user.handle.replace(/^@/, '')}` })
      });
    } else if (action === 'accept') {
      updated = await api<Relationship>(path, { method: 'PUT' });
    } else if (removing) {
      await api(path, { method: 'DELETE' });
    } else {
      await api(`${path}/block`, { method: action === 'block' ? 'PUT' : 'DELETE' });
    }
    if (actorKey !== currentActorKey()) return null;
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
      if (removing) chatEntities.relationships.remove(key);
      else if (updated && sameEntity(updated.user, user))
        chatEntities.relationships.upsert(updated);
      else throw new Error('Unexpected relationship response');
    }
    return [...chatEntities.relationships.values];
  } finally {
    mutatingRelationshipKeys.delete(key);
  }
}

export function contextMenuAnchorFromEvent(event: MouseEvent | KeyboardEvent): {
  x: number;
  y: number;
  trigger: HTMLElement | null;
} {
  const trigger = event.currentTarget instanceof HTMLElement ? event.currentTarget : null;
  if (event instanceof KeyboardEvent || (event.clientX === 0 && event.clientY === 0 && trigger)) {
    if (!trigger) return { x: 0, y: 0, trigger };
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
