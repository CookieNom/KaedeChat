const IMAGE_EXTENSION =
  /\.(?:apng|avif|bmp|heic|heif|dng|nef|arw|jxl|tiff?|gif|ico|jpe?g|png|svg|webp)$/i;
const VIDEO_EXTENSION = /\.(?:m4v|mov|mp4|ogv|webm|mkv|avi|ts|3gp|flv|wmv|mpe?g)$/i;

export function displayAttachmentFilename(filename: string): string {
  return filename.replace(/^(SPOILER_)+/, '') || filename;
}

export function formatAttachmentSize(size: number): string {
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / 1024 / 1024).toFixed(1)} MB`;
}

export function previewableMediaKind(file: Pick<File, 'name' | 'type'>): 'image' | 'video' | null {
  const normalized = file.type.split(';', 1)[0].trim().toLowerCase();
  if (normalized.startsWith('image/')) return 'image';
  if (normalized.startsWith('video/')) return 'video';
  if (!normalized || normalized === 'application/octet-stream') {
    const clean = displayAttachmentFilename(file.name);
    if (IMAGE_EXTENSION.test(clean)) return 'image';
    if (VIDEO_EXTENSION.test(clean)) return 'video';
  }
  return null;
}
