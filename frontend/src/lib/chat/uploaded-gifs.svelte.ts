import { chatEntities } from '$lib/stores/entities.svelte';
import { entityKey, parseCanonicalEntityRef, type FederatedIdentity } from './refs';
import type { Attachment } from './types';

export interface UploadedGif extends FederatedIdentity {
  title: string;
}

export function canFavoriteUpload(file: Attachment) {
  return (
    file.content_type === 'image/gif' &&
    file.scan_status === 'clean' &&
    file.encryption_mode !== 'e2ee' &&
    !file.history_media_url &&
    !file.private_media_url &&
    !!parseCanonicalEntityRef(entityKey(file)) &&
    !!chatEntities.currentUser
  );
}

const key = $derived(
  chatEntities.currentUser ? 'kaede.uploaded-gifs.v1.' + entityKey(chatEntities.currentUser) : null
);

function load(key: string | null): UploadedGif[] {
  if (!key) return [];
  try {
    const rows: unknown = JSON.parse(localStorage.getItem(key) ?? '[]');
    if (!Array.isArray(rows)) return [];
    return rows
      .filter(
        (row) =>
          row &&
          typeof row.title === 'string' &&
          typeof row.id === 'string' &&
          typeof row.origin_domain === 'string' &&
          parseCanonicalEntityRef(entityKey(row))
      )
      .slice(0, 100);
  } catch {
    return [];
  }
}

let items = $derived(load(key));

export const uploadedGifs = {
  get items() {
    return items;
  },
  has(file: FederatedIdentity) {
    return items.some((item) => entityKey(item) === entityKey(file));
  },
  toggle(file: UploadedGif) {
    if (!key) return;
    const next = this.has(file)
      ? items.filter((item) => entityKey(item) !== entityKey(file))
      : [file, ...items].slice(0, 100);
    try {
      localStorage.setItem(key, JSON.stringify(next));
    } catch {
      // Keep favorites available for this session when storage is full.
    }
    items = next;
  }
};
