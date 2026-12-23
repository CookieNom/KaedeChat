// @vitest-environment happy-dom
import { mount, tick, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import CreatePollDialog from './CreatePollDialog.svelte';
import MessagePoll from './MessagePoll.svelte';
import type { PollCreatePayload } from '$lib/chat/rich-content';

it('keeps the custom emoji identity from the picker through an emoji-only poll answer', async () => {
  const target = document.body;
  const onCreate = vi.fn(async (_poll: PollCreatePayload) => {});
  const dialog = mount(CreatePollDialog, {
    target,
    props: {
      onCreate,
      onClose: vi.fn(),
      customEmojis: [
        {
          id: '42',
          origin_domain: 'chat.example',
          guild_id: '1',
          guild_domain: 'chat.example',
          animated: true,
          name: 'wave',
          value: '<a:wave:42@chat.example>',
          url: '/wave.gif'
        }
      ]
    }
  });
  try {
    await tick();
    for (const [selector, value] of [
      ['input[required]', 'Choose'],
      ['[aria-label="Answer 2"]', 'Other']
    ]) {
      const input = target.querySelector<HTMLInputElement>(selector)!;
      input.value = value;
      input.dispatchEvent(new Event('input', { bubbles: true }));
    }
    target.querySelector<HTMLButtonElement>('.answer-emoji')!.click();
    await tick();
    target.querySelector<HTMLButtonElement>('.custom-emojis button')!.click();
    await tick();
    target.querySelector<HTMLButtonElement>('button[type=submit]')!.click();
    await tick();
  } finally {
    await unmount(dialog);
  }
  const { question, answers } = onCreate.mock.calls[0][0];
  expect(answers[0].poll_media).toEqual({
    emoji: { id: '42@chat.example', name: 'wave', animated: true }
  });
  const message = mount(MessagePoll, {
    target,
    props: {
      channelRef: '2@chat.example',
      messageRef: '3@chat.example',
      poll: {
        question,
        answers: answers.map((answer, i) => ({ ...answer, answer_id: i + 1 })),
        expiry: '2099-01-01T00:00:00Z',
        layout_type: 1,
        allow_multiselect: false,
        results: { is_finalized: false, answer_counts: [] }
      }
    }
  });
  try {
    await tick();
    expect(target.querySelector<HTMLImageElement>('.poll-choice img')?.src).toBe(
      'https://chat.example/media/emojis/42/thumbnail_128'
    );
    expect(target.querySelector('.poll-vote')?.getAttribute('aria-label')).toContain(':wave:');
  } finally {
    await unmount(message);
  }
});

it('only ends voting after an explicit confirmation', async () => {
  const target = document.body;
  const onClosePoll = vi.fn(async () => {});
  const message = mount(MessagePoll, {
    target,
    props: {
      channelRef: '2@chat.example',
      messageRef: '3@chat.example',
      canClose: true,
      onClosePoll,
      poll: {
        question: { text: 'Lunch?' },
        answers: ['Pizza', 'Soup'].map((text, i) => ({ answer_id: i + 1, poll_media: { text } })),
        expiry: '2099-01-01T00:00:00Z',
        layout_type: 1,
        allow_multiselect: false,
        results: { is_finalized: false, answer_counts: [] }
      }
    }
  });
  try {
    await tick();
    const close = target.querySelector<HTMLButtonElement>('.poll-close')!;
    const dialog = target.querySelector<HTMLDialogElement>('dialog.action-dialog')!;
    close.click();
    expect(dialog.open).toBe(true);
    dialog.querySelector<HTMLButtonElement>('.secondary-button')!.click();
    expect(dialog.open).toBe(false);
    expect(onClosePoll).not.toHaveBeenCalled();

    close.click();
    dialog.querySelector<HTMLButtonElement>('.danger-button')!.click();
    expect(dialog.open).toBe(false);
    expect(onClosePoll).toHaveBeenCalledTimes(1);
  } finally {
    await unmount(message);
  }
});
