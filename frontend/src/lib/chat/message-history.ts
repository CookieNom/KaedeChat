import type { Dispatch } from '$lib/gateway/client';
import { api, ApiError } from '$lib/api/client';
import { entityRef } from './refs';
import type { Message } from './types';

// Inspect the server's newest-first page before sorting it for display.
export function guildHistoryBoundary(messages: Message[], around = false) {
  const oldest = messages.at(-1);
  const unavailable = oldest?.history_page_error_code === 'FEDERATED_GUILD_HISTORY_UNAVAILABLE';
  const complete = oldest?.history_page_complete;
  return {
    unavailable,
    hasEarlier: Boolean(
      oldest &&
      complete !== true &&
      (complete === false || around || unavailable || messages.length === 50)
    )
  };
}

// Only server rows form a paging boundary. A local send may sort after
// the newest contiguous message while it is queued or waiting for retry.
export function newerMessagePath(channel: string, messages: Message[]) {
  const path = `/channels/${encodeURIComponent(channel)}/messages`;
  const cursor = messages.findLast(
    (row) => !row.pending && !row.failed && !row.queued && /^\d+$/.test(row.id)
  );
  return cursor ? `${path}?after=${encodeURIComponent(entityRef(cursor))}` : path;
}

export async function loadMessageHistory(
  channelRef: string,
  around: string | null,
  request: <T>(path: string) => Promise<T> = api
): Promise<{ messages: Message[]; hasLater: boolean }> {
  const path = `/channels/${encodeURIComponent(channelRef)}/messages`;
  const messages = await request<Message[]>(
    `${path}${around ? `?around=${encodeURIComponent(around)}` : ''}`
  );
  // Around pages can already contain the latest message, even when full.
  // The API returns newest first; check beyond that boundary before offering pagination.
  const newer =
    around && messages.length
      ? await request<Message[]>(
          `${path}?after=${encodeURIComponent(entityRef(messages[0]))}&limit=1`
        ).catch((error: unknown) => {
          if (!(error instanceof ApiError) || error.code !== 'FEDERATED_GUILD_HISTORY_UNAVAILABLE')
            throw error;
          // Keep the readable page and allow a manual retry towards newer messages.
          return [messages[0]];
        })
      : [];
  return { messages, hasLater: newer.length > 0 };
}

// A snapshot can contain any prefix of the events received during its request.
// Re-read only affected rows instead of adding deltas that may already be counted.
export function watchHistoryCounts(
  gateway: EventTarget,
  isCurrent: () => boolean,
  apply: (key: string, patch: (message: Message) => Message) => void
) {
  const changed = new Map<string, Set<'poll' | 'reaction'>>();
  const receive = (event: Event) => {
    const { t, d } = (event as CustomEvent<Dispatch>).detail;
    const data = d as Partial<Message> & { message_id?: string; message_domain?: string };
    if (!data || typeof data !== 'object') return;
    const poll = t === 'MESSAGE_POLL_VOTE_ADD' || t === 'MESSAGE_POLL_VOTE_REMOVE';
    const clear = t === 'MESSAGE_REACTION_REMOVE_ALL' || t === 'MESSAGE_REACTION_REMOVE_EMOJI';
    if (
      !poll &&
      !clear &&
      t !== 'MESSAGE_REACTION_ADD' &&
      t !== 'MESSAGE_REACTION_REMOVE' &&
      !(t === 'MESSAGE_UPDATE' && 'reaction' in data)
    )
      return;
    const key =
      poll || clear
        ? `${data.message_id}@${data.message_domain}`
        : `${data.id}@${data.origin_domain}`;
    const fields = changed.get(key) ?? new Set<'poll' | 'reaction'>();
    fields.add(poll ? 'poll' : 'reaction');
    changed.set(key, fields);
  };
  gateway.addEventListener('dispatch', receive);

  async function refresh(key: string, message: Message) {
    const channel = `${message.channel_id}@${message.channel_domain}`;
    const path = `/channels/${encodeURIComponent(channel)}/messages?around=${encodeURIComponent(key)}&limit=1`;
    const fields = changed.get(key)!;
    // A newer vote can race the repair too. Retry once, never overwrite a newer event.
    for (let attempt = 0; attempt < 2 && isCurrent(); attempt++) {
      changed.delete(key);
      const [fresh] = await api<Message[]>(path);
      if (!isCurrent() || !fresh || entityRef(fresh) !== key || fresh.deleted_at) return;
      const newer = changed.get(key);
      if (newer) {
        for (const field of newer) fields.add(field);
        continue;
      }
      apply(key, (item) => {
        if (item.deleted_at || entityRef(item) !== key) return item;
        // Only accept counts for the answers already verified on this client.
        const results = fresh.poll?.results;
        const poll = item.poll;
        const updatePoll =
          fields.has('poll') &&
          poll &&
          !poll.results.is_finalized &&
          typeof results?.is_finalized === 'boolean' &&
          Array.isArray(results.answer_counts) &&
          results.answer_counts.length === poll.answers?.length &&
          results.answer_counts.every(
            (count, index) =>
              count.id === poll.answers[index].answer_id &&
              Number.isSafeInteger(count.count) &&
              count.count >= 0 &&
              typeof count.me_voted === 'boolean'
          );
        return {
          ...item,
          ...(fields.has('reaction') && {
            reaction_counts: fresh.reaction_counts,
            reacted_emoji: fresh.reacted_emoji
          }),
          ...(updatePoll && { poll: { ...poll, results } })
        };
      });
      return;
    }
  }

  return (items: Message[]) => {
    const stop = () => gateway.removeEventListener('dispatch', receive);
    if (!isCurrent() || !changed.size) return stop();
    const targets = new Map<string, Message>();
    for (const item of items) {
      const key = entityRef(item);
      if (changed.has(key) && !item.deleted_at) targets.set(key, item);
    }
    // Keep the loaded history usable if a follow-up request fails.
    void Promise.allSettled(Array.from(targets, ([key, item]) => refresh(key, item))).finally(stop);
  };
}

export async function initialGuildHistory(
  channelRef: string,
  around: string | null,
  request: <T>(path: string) => Promise<T> = api
): Promise<{ messages: Message[]; hasLater: boolean; unavailable?: boolean }> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await loadMessageHistory(channelRef, around, request);
    } catch (error) {
      if (!(error instanceof ApiError) || error.code !== 'FEDERATED_GUILD_HISTORY_UNAVAILABLE')
        throw error;
      const delay = error.retryAfterMs;
      if (
        attempt === 0 &&
        error.status === 503 &&
        error.detail.reason === 'local_busy' &&
        delay !== null &&
        delay > 0 &&
        delay <= 1000
      ) {
        await new Promise((resolve) => setTimeout(resolve, delay));
        continue;
      }
      // Opening the channel and sending a message must still work during an outage.
      return { messages: [], hasLater: false, unavailable: true };
    }
  }
}
