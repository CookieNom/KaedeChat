import { describe, expect, it } from 'vitest';

import {
  discardAttachments,
  messageCount,
  pendingMessageSend,
  withoutSubmittedUploads
} from './outbox';

it('allows a full message and counts every extra character in the draft', () => {
  const full = 'a'.repeat(3000);
  expect(messageCount(full)).toEqual({ overLimit: false, label: '3000/3000' });
  expect(messageCount(full + 'b')).toEqual({ overLimit: true, label: '-1' });
  expect(messageCount(full + 'bc ')).toEqual({ overLimit: true, label: '-3' });
});

describe('pending message sends', () => {
  it('preserves an explicit nonce and snapshots mutable input arrays', () => {
    const attachmentIds = ['10'];
    const mentionUserIds = ['20@example.test'];
    const send = pendingMessageSend('hello', attachmentIds, mentionUserIds, 'stable-nonce');

    attachmentIds.push('11');
    mentionUserIds.push('21@example.test');

    expect(send).toMatchObject({
      clientNonce: 'stable-nonce',
      content: 'hello',
      attachmentIds: ['10'],
      mentionUserIds: ['20@example.test']
    });
  });

  it('keeps the reply reference across attachment retries', () => {
    const send = pendingMessageSend('reply', ['10'], ['20@example.test'], 'stable-nonce', '30');

    expect(discardAttachments(send)).toEqual({
      clientNonce: 'stable-nonce',
      content: 'reply',
      encryptedAttachments: [],
      attachmentIds: [],
      mentionUserIds: ['20@example.test'],
      referencedMessageId: '30',
      stickerIds: [],
      stickerItems: [],
      encryptedAllowedMentions: null,
      repliedUserRef: null,
      tts: false
    });
    expect(send.attachmentIds).toEqual(['10']);
  });

  it('clears only uploads submitted by the completed request', () => {
    const uploads = [
      { key: 'submitted', attachmentId: '10' },
      { key: 'new', attachmentId: '11' },
      { key: 'uploading' }
    ];

    expect(withoutSubmittedUploads(uploads, ['10'])).toEqual([
      { key: 'new', attachmentId: '11' },
      { key: 'uploading' }
    ]);
  });
});
