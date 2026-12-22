// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync, tick } from 'svelte';
import { createClassComponent } from 'svelte/legacy';
import ThreadsPanel from './ThreadsPanel.svelte';
import ThreadHeader from './ThreadHeader.svelte';
import MessageRow from './MessageRow.svelte';
import { chatEntities } from '$lib/stores/entities.svelte';
import { rememberReaction } from '$lib/chat/reactions';
import type { Channel, Guild, Message } from '$lib/chat/types';

const media = vi.hoisted(() => ({ copy: vi.fn().mockResolvedValue(undefined), load: vi.fn() }));
vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api: vi.fn().mockResolvedValue({ bookmarked: false })
}));
vi.mock('$lib/media/authenticated', async (original) => ({
  ...(await original<typeof import('$lib/media/authenticated')>()),
  authenticatedMedia: media.load,
  copyAuthenticatedImage: media.copy
}));
let component: ReturnType<typeof createClassComponent> | undefined;
afterEach(() => {
  component?.$destroy();
  component = undefined;
  document.body.replaceChildren();
  vi.restoreAllMocks();
  vi.clearAllMocks();
  localStorage.clear();
});
const guild = { id: '1', origin_domain: 'chat.example', name: 'Guild' } as Guild;
const parent = {
  id: '2',
  origin_domain: 'chat.example',
  guild_id: '1',
  guild_domain: 'chat.example',
  type: 15,
  name: 'Forum'
} as Channel;
const outside = () =>
  document.body.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
const escape = () =>
  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
const button = (label: string) =>
  Array.from(document.querySelectorAll<HTMLButtonElement>('button')).find(
    (item) => item.textContent?.trim() === label
  )!;

describe('Discord parity interactions', () => {
  it('marks a tagged reply for its recipient and clears the selection when cancelled', () => {
    const author = {
      id: '8',
      origin_domain: 'chat.example',
      username: 'Cookie',
      display_name: null,
      avatar_hash: null,
      handle: 'Cookie@chat.example'
    };
    const message = {
      id: '3',
      origin_domain: 'chat.example',
      channel_id: '2',
      channel_domain: 'chat.example',
      content: 'Hi',
      flags: 0,
      message_type: 19,
      created_at: '2026-01-01T00:00:00Z',
      author_id: '7',
      author_domain: 'chat.example',
      author: { ...author, id: '7', username: 'Avo' },
      attachments: [],
      embeds: [],
      components: [],
      sticker_items: [],
      reactions: [],
      referenced_message: {
        id: '1',
        author,
        author_id: author.id,
        author_domain: author.origin_domain,
        content: 'Hello'
      },
      mention_user_refs: [author],
      direct_mention_user_refs: [author]
    } as unknown as Message;
    const previous = chatEntities.currentUser;
    try {
      chatEntities.currentUser = author;
      component = createClassComponent({
        component: MessageRow,
        target: document.body,
        props: { message, replyTarget: true }
      });
      flushSync();
      const row = document.querySelector('.message-row')!;
      expect(row.classList.contains('reply-target')).toBe(true);
      component.$set({ replyTarget: false });
      flushSync();
      expect(row.classList.contains('reply-target')).toBe(false);
      expect(row.classList.contains('mentioned')).toBe(true);
      expect(row.querySelector('.message-reply-reference strong')?.textContent).toBe('@Cookie');
      component.$set({
        message: { ...message, mention_user_refs: [], direct_mention_user_refs: [] }
      });
      flushSync();
      expect(row.classList.contains('mentioned')).toBe(false);
      expect(row.querySelector('.message-reply-reference strong')?.textContent).toBe('Cookie');

      component.$set({
        message: { ...message, direct_mention_user_refs: [], mention_everyone: true }
      });
      flushSync();
      expect(row.classList.contains('mentioned')).toBe(false);
      expect(row.querySelector('.message-reply-reference strong')?.textContent).toBe('Cookie');
    } finally {
      chatEntities.currentUser = previous;
    }
  });

  it.each([
    { kind: 'ordinary', flags: 0, poll: undefined, canEdit: true, canDelete: true, edit: true },
    { kind: 'voice', flags: 1 << 13, poll: undefined, canEdit: true, canDelete: true, edit: false },
    {
      kind: 'poll',
      flags: 0,
      poll: {
        question: { text: 'Question' },
        answers: [],
        expiry: '2027-01-01T00:00:00Z',
        results: { is_finalized: false, answer_counts: [] }
      },
      canEdit: true,
      canDelete: true,
      edit: false
    },
    {
      kind: 'other author',
      flags: 0,
      poll: undefined,
      canEdit: false,
      canDelete: false,
      edit: false
    },
    { kind: 'moderator', flags: 0, poll: undefined, canEdit: false, canDelete: true, edit: false },
    {
      kind: 'delete denied',
      flags: 0,
      poll: undefined,
      canEdit: true,
      canDelete: false,
      edit: true
    }
  ])(
    'limits $kind message menu mutations independently',
    async ({ flags, poll, canEdit, canDelete, edit }) => {
      const onDelete = vi.fn();
      const message = {
        id: '3',
        origin_domain: 'chat.example',
        channel_id: '2',
        channel_domain: 'chat.example',
        content: 'Message',
        flags,
        poll,
        message_type: 0,
        created_at: '2026-01-01T00:00:00Z',
        author_id: '7',
        author_domain: 'chat.example',
        author: { id: '7', origin_domain: 'chat.example', username: 'author' },
        attachments: [],
        embeds: [],
        components: [],
        sticker_items: [],
        reactions: []
      } as unknown as Message;
      component = createClassComponent({
        component: MessageRow,
        target: document.body,
        props: { message, canEdit, canDelete, onEdit: vi.fn(), onDelete }
      });
      flushSync();
      document
        .querySelector('.message-row')!
        .dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
      await tick();
      await tick();
      expect(
        [...document.querySelectorAll('button span')].some(
          (span) => span.textContent === 'Edit Message'
        )
      ).toBe(edit);
      expect(Boolean(button('Delete Message'))).toBe(canDelete);
      if (canDelete) {
        button('Delete Message').click();
        await tick();
        component.$set({ canDelete: false });
        await tick();
        expect(button('Delete')).toBeUndefined();
        expect(onDelete).not.toHaveBeenCalled();
      }
    }
  );

  it('dismisses the Threads panel on outside pointer presses and Escape', async () => {
    component = createClassComponent({
      component: ThreadsPanel,
      target: document.body,
      props: {
        guild,
        parent,
        activeThreads: [],
        archivedThreads: [],
        onOpen: vi.fn(),
        onCreate: vi.fn()
      }
    });
    flushSync();
    const summary = document.querySelector<HTMLElement>('[aria-label="Threads"]')!;
    const menu = summary.parentElement as HTMLDetailsElement;
    summary.click();
    await tick();
    expect(menu.open).toBe(true);
    summary.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
    await tick();
    expect(menu.open).toBe(true);
    outside();
    await tick();
    expect(menu.open).toBe(false);
    summary.click();
    await tick();
    expect(menu.open).toBe(true);
    escape();
    await tick();
    expect(menu.open).toBe(false);
    expect(document.activeElement).toBe(summary);
  });

  it('closes forum posts and dismisses the post actions menu', async () => {
    const lock = vi.fn();
    const report = vi.fn();
    const thread = {
      ...parent,
      id: '3',
      type: 11,
      parent_id: '2',
      parent_domain: 'chat.example',
      name: 'Post',
      archived: false,
      locked: false
    } as Channel;
    component = createClassComponent({
      component: ThreadHeader,
      target: document.body,
      props: {
        guild,
        parent,
        thread,
        canManage: true,
        onMembership: vi.fn(),
        onNotifications: vi.fn(),
        onRename: vi.fn(),
        onEncryption: vi.fn(),
        onInvitable: vi.fn(),
        onArchive: vi.fn(),
        onLock: lock,
        onReport: report,
        onMemberChange: vi.fn(),
        onPin: vi.fn(),
        onTagsChange: vi.fn(),
        onDelete: vi.fn()
      }
    });
    flushSync();
    const summary = document.querySelector<HTMLElement>('[aria-label="Thread actions"]')!;
    const menu = summary.parentElement as HTMLDetailsElement;
    for (const dismiss of [outside, escape]) {
      summary.click();
      expect(menu.open).toBe(true);
      summary.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
      expect(menu.open).toBe(true);
      dismiss();
      expect(menu.open).toBe(false);
    }
    summary.click();
    button('Close Post').click();
    expect(lock).toHaveBeenCalledExactlyOnceWith(true);
    expect(menu.open).toBe(false);
    component.$set({ thread: { ...thread, archived: true, locked: true } });
    await tick();
    expect(document.querySelector('.thread-title')?.textContent).toContain('Closed');
    summary.click();
    button('Reopen Post').click();
    expect(lock.mock.calls).toEqual([[true], [false]]);
    expect(menu.open).toBe(false);
    component.$set({ canManage: false });
    await tick();
    summary.click();
    expect(menu.open).toBe(true);
    button('Report Post').click();
    expect(report).toHaveBeenCalledOnce();
    expect(menu.open).toBe(false);
  });

  it.each(
    [390, 1280].flatMap((width) =>
      [[], ['🎉'], ['🎉', '😎', '🚀', '👀', '💯']].map((history) => ({ width, history }))
    )
  )(
    'keeps four reactions first in message and image menus at $width with history $history',
    async ({ width, history }) => {
      vi.spyOn(window, 'innerWidth', 'get').mockReturnValue(width);
      for (const emoji of history) rememberReaction('menu-test', emoji);
      const message = {
        id: '3',
        origin_domain: 'chat.example',
        channel_id: '2',
        channel_domain: 'chat.example',
        content: 'A photo',
        flags: 0,
        message_type: 0,
        created_at: '2026-01-01T00:00:00Z',
        edited_at: null,
        author: {
          id: '7',
          origin_domain: 'chat.example',
          username: 'author',
          display_name: null,
          avatar_hash: null
        },
        attachments: [
          {
            id: '8',
            origin_domain: 'chat.example',
            filename: 'photo.png',
            content_type: 'image/png',
            size: 40,
            scan_status: 'clean',
            encryption_mode: 'plaintext',
            variants: {}
          }
        ],
        embeds: [],
        components: [],
        sticker_items: [],
        reactions: []
      } as unknown as Message;
      const markRead = vi.fn();
      component = createClassComponent({
        component: MessageRow,
        target: document.body,
        props: { message, canReact: true, onToggleReaction: vi.fn(), reactionUserKey: 'menu-test' }
      });
      flushSync();
      const assertReactionsFirst = async () => {
        await tick();
        await tick();
        const menu = document.querySelector('.message-context-menu')!;
        const row = menu.querySelector('.quick-reactions')!;
        expect(menu.firstElementChild).toBe(row);
        const reactions = [...row.querySelectorAll<HTMLButtonElement>('button')];
        expect(reactions).toHaveLength(4);
        expect(new Set(reactions.map((item) => item.title)).size).toBe(4);
        expect([...menu.querySelectorAll('[role="menuitem"]')].slice(0, 4)).toEqual(reactions);
        expect(reactions.every((item) => !item.disabled && item.textContent?.trim())).toBe(true);
      };
      document
        .querySelector('.message-row')!
        .dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
      await assertReactionsFirst();
      expect(button('Mark as Read')).toBeUndefined();
      component.$set({ onMarkRead: markRead, markingRead: true });
      await tick();
      expect(button('Mark as Read').disabled).toBe(true);
      button('Mark as Read').click();
      expect(markRead).not.toHaveBeenCalled();
      component.$set({ markingRead: false });
      await tick();
      button('Mark as Read').click();
      await tick();
      expect(markRead).toHaveBeenCalledOnce();
      expect(document.querySelector('.message-context-menu')).toBeNull();
      document
        .querySelector('[aria-label="Open photo.png"]')!
        .dispatchEvent(new MouseEvent('contextmenu', { bubbles: true, cancelable: true }));
      await tick();
      await assertReactionsFirst();
      const menu = document.querySelector('[role="menu"]')!;
      expect(menu).not.toBeNull();
      expect(menu.textContent).toContain('Report Message');
      expect(menu.textContent).toContain('Copy Message Link');
      button('Copy Image').click();
      await tick();
      expect(media.copy).toHaveBeenCalledExactlyOnceWith({
        path: '/media/chat.example/8/original',
        contentType: 'image/png'
      });
      expect(document.querySelector('[role="menu"]')).toBeNull();
      await vi.waitFor(() =>
        expect(document.body.textContent).toContain('Image copied to clipboard.')
      );
    }
  );

  it('shows quick reactions, add reaction, reply, and forward in the message hover toolbar', async () => {
    for (const emoji of ['🎉', '🎉', '🎉', '🔥', '🔥', '😎']) rememberReaction('hover-test', emoji);
    // A frequently used emoji from a different room is no longer available here.
    for (let i = 0; i < 4; i++) rememberReaction('hover-test', '<:secret:19@chat.example>');
    const message = {
      id: '11',
      origin_domain: 'chat.example',
      channel_id: '2',
      channel_domain: 'chat.example',
      content: 'Hello hover toolbar',
      flags: 0,
      message_type: 0,
      created_at: '2026-01-01T00:00:00Z',
      edited_at: null,
      author: {
        id: '7',
        origin_domain: 'chat.example',
        username: 'author',
        display_name: null,
        avatar_hash: null
      },
      attachments: [],
      embeds: [],
      components: [],
      sticker_items: [],
      reactions: []
    } as unknown as Message;
    const onToggleReaction = vi.fn();
    const onReply = vi.fn();
    const onForward = vi.fn();
    const onDelete = vi.fn();
    const onTogglePin = vi.fn();
    component = createClassComponent({
      component: MessageRow,
      target: document.body,
      props: {
        message,
        canReact: true,
        onToggleReaction,
        onReply,
        onForward,
        onDelete,
        canDelete: true,
        onTogglePin,
        reactionUserKey: 'hover-test'
      }
    });
    flushSync();
    await tick();

    const toolbar = document.querySelector('.message-hover-toolbar')!;
    expect(toolbar).not.toBeNull();
    const quickButtons = [...toolbar.querySelectorAll<HTMLButtonElement>('button.quick-reaction')];
    expect(quickButtons.map((item) => item.title)).toEqual([
      'React with 🎉',
      'React with 🔥',
      'React with 😎'
    ]);

    quickButtons[0].click();
    await vi.waitFor(() => expect(onToggleReaction).toHaveBeenCalledWith(message, '🎉', false));
    const addReactionButton = toolbar.querySelector<HTMLButtonElement>(
      'button[aria-label="Add Reaction"]'
    )!;
    await vi.waitFor(() => expect(addReactionButton.disabled).toBe(false));

    toolbar.querySelector<HTMLButtonElement>('button[aria-label="Reply"]')!.click();
    expect(onReply).toHaveBeenCalledExactlyOnceWith(message);

    toolbar.querySelector<HTMLButtonElement>('button[aria-label="Forward message"]')!.click();
    expect(onForward).toHaveBeenCalledExactlyOnceWith(message);

    const row = document.querySelector('.message-row')!;
    row.dispatchEvent(new PointerEvent('pointerenter', { pointerType: 'mouse' }));
    await tick();
    expect(toolbar.querySelector('.quick-delete')).toBeNull();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Shift', shiftKey: true }));
    await tick();
    expect(toolbar.querySelector('.quick-reaction')).toBeNull();
    expect(toolbar.querySelector('[aria-label="Edit Message"]')).toBeNull();
    const shiftClick = () => new MouseEvent('click', { bubbles: true, shiftKey: true });
    toolbar.querySelector('[aria-label="Pin Message"]')!.dispatchEvent(shiftClick());
    expect(onTogglePin).toHaveBeenCalledWith(message, true, true);
    const remove = toolbar.querySelector<HTMLButtonElement>('.quick-delete')!;
    remove.click();
    expect(onDelete).not.toHaveBeenCalled();
    remove.dispatchEvent(shiftClick());
    remove.dispatchEvent(shiftClick());
    expect(onDelete).toHaveBeenCalledExactlyOnceWith(message);
    window.dispatchEvent(new KeyboardEvent('keyup', { key: 'Shift' }));
    await tick();
    expect(toolbar.querySelector('.quick-delete')).toBeNull();
    expect(toolbar.querySelector('.quick-reaction')).not.toBeNull();

    row.dispatchEvent(new PointerEvent('pointerleave'));
    component.$set({ canDelete: false });
    await tick();
    row.dispatchEvent(new PointerEvent('pointerenter', { pointerType: 'mouse', shiftKey: true }));
    await tick();
    expect(toolbar.querySelector('[aria-label="Copy Message Link"]')).not.toBeNull();
    expect(toolbar.querySelector('.quick-delete')).toBeNull();
    window.dispatchEvent(new Event('blur'));
    await tick();
    expect(toolbar.querySelector('[aria-label="Copy Message Link"]')).toBeNull();

    addReactionButton.click();
    await tick();
    expect(document.querySelector('.message-context-menu .reaction-picker')).not.toBeNull();
  });
});
