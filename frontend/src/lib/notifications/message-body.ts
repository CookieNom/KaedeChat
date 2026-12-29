import type { Message } from '$lib/chat/types';

export function messageNotificationBody(
  message: Pick<Message, 'content' | 'e2ee' | 'attachments'>
): string {
  if (message.e2ee == null) {
    const preview = message.content?.trim().slice(0, 180);
    if (preview) return preview;
  }
  if (message.attachments?.length) return 'Sent an attachment';
  return message.e2ee != null ? 'Sent an encrypted message' : 'Sent a message';
}
