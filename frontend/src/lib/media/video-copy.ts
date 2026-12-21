import type { Attachment } from '$lib/chat/types';
import { dmHistoryAttachmentMediaPath, type AuthenticatedMediaSource } from './authenticated';

export interface VideoPosition {
  position: number;
  playing: boolean;
  muted: boolean;
  volume: number;
}

// Derive the path from the authenticated attachment, never from a URL or
// storage key in the variant metadata. History needs its own signed MP4 path.
export function videoCopy(
  attachment: Attachment | undefined
): AuthenticatedMediaSource | undefined {
  const copy = attachment?.variants?.h264;
  if (
    !attachment ||
    attachment.scan_status !== 'clean' ||
    !attachment.content_type.startsWith('video/') ||
    attachment.encryption_mode === 'e2ee' ||
    attachment.private_media_url ||
    copy?.content_type !== 'video/mp4' ||
    !copy.size ||
    !Number.isSafeInteger(copy.size) ||
    copy.size < 1
  )
    return;
  const history = attachment.history_media_url
    ? dmHistoryAttachmentMediaPath(
        attachment.origin_domain,
        attachment.id,
        'h264',
        attachment.history_h264_url
      )
    : null;
  if (attachment.history_media_url && !history) return;
  return {
    path:
      history ??
      `/media/${encodeURIComponent(attachment.origin_domain)}/${encodeURIComponent(attachment.id)}/h264`,
    contentType: 'video/mp4',
    size: copy.size
  };
}

export function videoCopyName(filename: string) {
  return filename.replace(/\.[^./]+$/, '') + '.mp4';
}
