// @vitest-environment happy-dom
import { flushSync, mount, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import type { Message } from '$lib/chat/types';
import CreateThreadDialog from './CreateThreadDialog.svelte';
import MessageRow from './MessageRow.svelte';
import PinnedMessagesPanel from './PinnedMessagesPanel.svelte';

it.each([
  ['**bold** *italic* `code`', 'bold italic code'],
  ['Plain text & 2 < 3', 'Plain text & 2 < 3'],
  ['[label](https://example.org) ||hidden|| <button>ok</button>', 'label ••• <button>ok</button>']
])('renders %s in reply, pin and thread previews', async (content, expected) => {
  const target = document.createElement('div');
  const message = {
    id: '1',
    origin_domain: 'chat.example',
    channel_id: '2',
    channel_domain: 'chat.example',
    author: { id: '3', origin_domain: 'chat.example', username: 'Ada' },
    created_at: '2026-01-01T00:00:00Z',
    content,
    attachments: [],
    reactions: []
  } as unknown as Message;
  const reply = { ...message, id: '4', message_type: 19, referenced_message: message };
  const components = [
    mount(MessageRow, { target, props: { message: reply } }),
    mount(PinnedMessagesPanel, {
      target,
      props: { messages: [message], onClose: vi.fn(), onJump: vi.fn() }
    }),
    mount(CreateThreadDialog, {
      target,
      props: { message, onClose: vi.fn(), onCreate: vi.fn() }
    })
  ];
  try {
    flushSync();
    for (const selector of [
      '.message-reply-reference > span:last-child',
      '.pinned-message-content',
      '.starter > span'
    ]) {
      const preview = target.querySelector(selector);
      expect.soft(preview?.textContent, selector).toBe(expected);
      expect.soft(preview?.querySelector('a, button, img'), selector).toBeNull();
      if (content.startsWith('**')) {
        expect.soft(preview?.querySelector('strong')?.textContent, selector).toBe('bold');
        expect.soft(preview?.querySelector('em')?.textContent, selector).toBe('italic');
        expect.soft(preview?.querySelector('code')?.textContent, selector).toBe('code');
      }
    }
  } finally {
    await Promise.all(components.map((component) => unmount(component)));
  }
});

it('renders a linked thread card with connector spine, latest reply preview, and click handler', async () => {
  const target = document.createElement('div');
  const onOpenThread = vi.fn();
  const thread = {
    id: '10',
    origin_domain: 'chat.example',
    guild_id: '9',
    guild_domain: 'chat.example',
    parent_id: '2',
    parent_domain: 'chat.example',
    type: 11,
    name: 'works',
    message_count: 1,
    last_message: {
      id: '11',
      origin_domain: 'chat.example',
      channel_id: '10',
      channel_domain: 'chat.example',
      author: { id: '3', origin_domain: 'chat.example', username: 'Ada', display_name: 'Ada' },
      created_at: new Date(Date.now() - 120_000).toISOString(),
      content: '**hello**!',
      attachments: []
    }
  };
  const message = {
    id: '10',
    origin_domain: 'chat.example',
    channel_id: '2',
    channel_domain: 'chat.example',
    author: { id: '3', origin_domain: 'chat.example', username: 'Ada', display_name: 'Ada' },
    created_at: '2026-01-01T00:00:00Z',
    content: 'lets do my works',
    flags: 1 << 5,
    thread,
    attachments: [],
    reactions: []
  } as unknown as Message;
  const component = mount(MessageRow, { target, props: { message, onOpenThread } });
  try {
    flushSync();
    expect(target.querySelector('.thread-preview-spine')).not.toBeNull();
    const card = target.querySelector('.thread-preview-card') as HTMLButtonElement | null;
    expect(card).not.toBeNull();
    expect(card?.querySelector('.thread-preview-header > strong')?.textContent).toBe('works');
    expect(card?.querySelector('.thread-preview-header > b')?.textContent).toContain('1');
    expect(card?.querySelector('.thread-preview-author')?.textContent).toBe('Ada');
    expect(card?.querySelector('.thread-preview-snippet strong')?.textContent).toBe('hello');
    expect(card?.querySelector('.thread-preview-time')?.textContent).toBe('2m ago');
    card?.click();
    expect(onOpenThread).toHaveBeenCalledWith(thread);
  } finally {
    await unmount(component);
  }
});
