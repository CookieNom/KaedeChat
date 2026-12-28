import { api, ApiError } from '$lib/api/client';
import { translate } from '$lib/ui/locale';
import { SvelteMap } from 'svelte/reactivity';

export interface PublicStatus {
  forum_public: boolean;
  topic_public: boolean | null;
  author_eligible: boolean;
  confirmed: boolean;
  /** This account's own messages in the topic that are not public yet. */
  older_posts: number;
  forum_id: string | null;
  indexable: boolean;
  shopping: boolean;
  alias: string | null;
  display_name: string;
  url: string | null;
}

export type PublicWrite = 'topic' | 'reply' | 'older';

export const PUBLIC_ALIAS_MAX_LENGTH = 50;

const CONFIRMATION_ERRORS = new Set([
  'PUBLIC_FORUM_APP_UPDATE_REQUIRED',
  'PUBLIC_FORUM_CONFIRMATION_REQUIRED',
  'PUBLIC_FORUM_CHANGED'
]);

export class PublicPostCancelled extends Error {
  constructor() {
    super(translate('public_forum_cancelled'));
    this.name = 'PublicPostCancelled';
  }
}

/** Whether this account's next topic or reply, or its older posts, can be on the public web. */
export function postsPublicly(status: PublicStatus | null | undefined, kind: PublicWrite): boolean {
  if (!status?.forum_public || !status.author_eligible) return false;
  if (kind === 'older') return status.older_posts > 0;
  return kind === 'topic' || Boolean(status.topic_public);
}

const channelPath = (channelRef: string) => `/channels/${encodeURIComponent(channelRef)}`;

function fetchPublicStatus(channelRef: string): Promise<PublicStatus> {
  return api<PublicStatus>(`${channelPath(channelRef)}/public-status`);
}

export function confirmPublicForum(
  channelRef: string,
  shown: PublicStatus,
  alias: string
): Promise<PublicStatus> {
  return api<PublicStatus>(`${channelPath(channelRef)}/public-confirmation`, {
    method: 'PUT',
    body: JSON.stringify({
      forum_id: shown.forum_id,
      indexable: shown.indexable,
      shopping: shown.shopping,
      alias: alias.trim() || null
    })
  });
}

interface PendingConfirmation {
  channelRef: string;
  kind: PublicWrite;
  status: PublicStatus;
  resolve: (status: PublicStatus | null) => void;
}

/** Tracks which open conversations are public, and gets consent before posting there. */
export class PublicPosting {
  pending = $state.raw<PendingConfirmation | null>(null);
  #statuses = new SvelteMap<string, PublicStatus>();
  // eslint-disable-next-line svelte/prefer-svelte-reactivity -- Requests are never rendered.
  #requests = new Map<string, Promise<PublicStatus>>();

  status(channelRef: string): PublicStatus | null {
    return this.#statuses.get(channelRef) ?? null;
  }

  load(channelRef: string, refresh = false): Promise<PublicStatus> {
    const active = this.#requests.get(channelRef);
    if (active && !refresh) return active;
    const request = fetchPublicStatus(channelRef).then(
      (status) => {
        if (this.#requests.get(channelRef) === request) this.#statuses.set(channelRef, status);
        return status;
      },
      (caught: unknown) => {
        // Let the next post try again.
        if (this.#requests.get(channelRef) === request) this.#requests.delete(channelRef);
        throw caught;
      }
    );
    this.#requests.set(channelRef, request);
    return request;
  }

  /** Answer the open question. Null means the author backed out. */
  settle(status: PublicStatus | null): void {
    const pending = this.pending;
    this.pending = null;
    if (status && pending) {
      this.#requests.set(pending.channelRef, Promise.resolve(status));
      this.#statuses.set(pending.channelRef, status);
    }
    pending?.resolve(status);
  }

  /** Resolves to the acknowledgement to send, or throws when the author backs out. */
  async prepare(channelRef: string, kind: PublicWrite): Promise<boolean> {
    // The server refuses an unacknowledged public post, so an unavailable status is safe here.
    const status = await this.load(channelRef).catch(() => null);
    if (!status || !postsPublicly(status, kind)) return false;
    if (status.confirmed) return true;
    return this.#confirm(channelRef, kind, status);
  }

  async run<T>(
    channelRef: string,
    kind: PublicWrite,
    post: (acknowledged: boolean) => Promise<T>
  ): Promise<T> {
    let acknowledged = await this.prepare(channelRef, kind);
    for (let attempt = 0; ; attempt += 1) {
      try {
        return await post(acknowledged);
      } catch (caught) {
        if (attempt >= 2 || !(caught instanceof ApiError) || !CONFIRMATION_ERRORS.has(caught.code))
          throw caught;
        const status = await this.load(channelRef, true);
        // What the author last saw is out of date. Always show them the current details.
        acknowledged = postsPublicly(status, kind)
          ? await this.#confirm(channelRef, kind, status)
          : false;
      }
    }
  }

  /** Make public what this account already wrote in a topic. Always asks first. */
  async publishOlder(channelRef: string): Promise<void> {
    const status = await this.load(channelRef, true);
    if (!postsPublicly(status, 'older')) return;
    if (!(await this.#confirm(channelRef, 'older', status))) return;
    const request = api<PublicStatus>(`${channelPath(channelRef)}/public-posts`, {
      method: 'POST'
    });
    const saved = await request;
    this.#requests.set(channelRef, request);
    this.#statuses.set(channelRef, saved);
  }

  async #confirm(channelRef: string, kind: PublicWrite, status: PublicStatus): Promise<boolean> {
    this.settle(null);
    const confirmed = await new Promise<PublicStatus | null>((resolve) => {
      this.pending = { channelRef, kind, status, resolve };
    });
    if (!confirmed) throw new PublicPostCancelled();
    return postsPublicly(confirmed, kind);
  }
}
