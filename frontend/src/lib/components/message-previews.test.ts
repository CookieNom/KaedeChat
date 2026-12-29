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
