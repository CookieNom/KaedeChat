import { beforeEach, expect, it, vi } from 'vitest';
import {
  PublicPostCancelled,
  PublicPosting,
  type PublicStatus
} from '$lib/chat/public-forums.svelte';

const network = vi.hoisted(() => {
  class ApiError extends Error {
    constructor(readonly code: string) {
      super(code);
    }
  }
  return { api: vi.fn(), ApiError };
});
vi.mock('$lib/api/client', () => network);

const topic = '7@example.org';
const status = (change: Partial<PublicStatus> = {}): PublicStatus => ({
  forum_public: true,
  topic_public: true,
  author_eligible: true,
  confirmed: false,
  older_posts: 0,
  forum_id: 'forum',
  indexable: false,
  shopping: false,
  alias: null,
  display_name: 'Riko',
  url: null,
  ...change
});

beforeEach(() => network.api.mockReset());

it('asks once, then acknowledges later replies without asking again', async () => {
  network.api.mockResolvedValue(status());
  const posting = new PublicPosting();
  const post = vi.fn().mockResolvedValue('saved');
  const first = posting.run(topic, 'reply', post);
  await vi.waitFor(() => expect(posting.pending?.status).toEqual(status()));
  expect(post).not.toHaveBeenCalled();
  posting.settle(status({ confirmed: true }));
  await expect(first).resolves.toBe('saved');
  await posting.run(topic, 'reply', post);
  expect(post.mock.calls).toEqual([[true], [true]]);
  expect(posting.pending).toBeNull();
});

it('posts nothing when the author backs out', async () => {
  network.api.mockResolvedValue(status());
  const posting = new PublicPosting();
  const post = vi.fn();
  const attempt = posting.run(topic, 'reply', post);
  await vi.waitFor(() => expect(posting.pending).not.toBeNull());
  posting.settle(null);
  await expect(attempt).rejects.toBeInstanceOf(PublicPostCancelled);
  expect(post).not.toHaveBeenCalled();
});

it.each([
  ['a members-only topic', { topic_public: false }],
  ['an account that cannot post publicly', { author_eligible: false }],
  ['a forum that is not public', { forum_public: false, topic_public: null }]
])('never acknowledges a reply for %s', async (_name, change) => {
  network.api.mockResolvedValue(status(change));
  const post = vi.fn().mockResolvedValue('saved');
  await new PublicPosting().run(topic, 'reply', post);
  expect(post).toHaveBeenCalledExactlyOnceWith(false);
});

it('shows current details when the forum changed after it was opened', async () => {
  // It was private when opened. An earlier confirmation must not skip the new question.
  network.api
    .mockResolvedValueOnce(status({ forum_public: false, topic_public: null }))
    .mockResolvedValueOnce(status({ confirmed: true, indexable: true }));
  const posting = new PublicPosting();
  const post = vi
    .fn()
    .mockRejectedValueOnce(new network.ApiError('PUBLIC_FORUM_APP_UPDATE_REQUIRED'))
    .mockResolvedValueOnce('saved');
  const attempt = posting.run(topic, 'reply', post);
  await vi.waitFor(() => expect(posting.pending?.status.indexable).toBe(true));
  posting.settle(status({ confirmed: true, indexable: true }));
  await expect(attempt).resolves.toBe('saved');
  expect(post.mock.calls).toEqual([[false], [true]]);
});

it('leaves unrelated errors to the composer', async () => {
  network.api.mockResolvedValue(status({ confirmed: true }));
  const post = vi.fn().mockRejectedValue(new network.ApiError('SLOWMODE_RATE_LIMITED'));
  await expect(new PublicPosting().run(topic, 'reply', post)).rejects.toThrow('SLOWMODE');
  expect(post).toHaveBeenCalledOnce();
});

it('publishes older posts only after asking, even with an earlier confirmation', async () => {
  const before = status({ confirmed: true, topic_public: false, older_posts: 2 });
  const after = status({ confirmed: true, topic_public: true });
  network.api.mockResolvedValueOnce(before).mockResolvedValueOnce(after);
  const posting = new PublicPosting();
  const attempt = posting.publishOlder(topic);
  await vi.waitFor(() => expect(posting.pending?.kind).toBe('older'));
  expect(network.api).toHaveBeenCalledOnce();
  posting.settle(before);
  await attempt;
  expect(network.api).toHaveBeenLastCalledWith(expect.stringContaining('/public-posts'), {
    method: 'POST'
  });
  expect(posting.status(topic)).toEqual(after);
});
