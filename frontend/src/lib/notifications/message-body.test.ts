import { describe, expect, it } from 'vitest';

import type { Attachment } from '$lib/chat/types';
import { messageNotificationBody } from './message-body';

describe('message notification body', () => {
  it('keeps encrypted text private before and after decryption', () => {
    const encrypted = { e2ee: {}, content: null, attachments: [] };
    expect(messageNotificationBody(encrypted)).toBe('Sent an encrypted message');
    const decrypted = { ...encrypted, decrypted_content: 'private text' };
    expect(messageNotificationBody(decrypted)).toBe('Sent an encrypted message');
    expect(messageNotificationBody({ ...decrypted, content: 'private text' })).toBe(
      'Sent an encrypted message'
    );
  });

  it('only announces an attachment when a file is present', () => {
    const attachments = [{ id: '60', filename: 'photo.png' } as Attachment];
    expect(messageNotificationBody({ content: null, attachments })).toBe('Sent an attachment');
    expect(messageNotificationBody({ content: null, attachments, e2ee: {} })).toBe(
      'Sent an attachment'
    );
    expect(messageNotificationBody({ content: '  ', attachments: [] })).toBe('Sent a message');
  });

  it('preserves trimmed, bounded previews for unencrypted text', () => {
    expect(messageNotificationBody({ content: '  hello  ', e2ee: null })).toBe('hello');
    expect(messageNotificationBody({ content: 'a'.repeat(181) })).toBe('a'.repeat(180));
  });
});
