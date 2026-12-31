// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  applicationAssetKey,
  guildAssetKey,
  mediaUploads,
  overallUploadProgress,
  userAssetKey
} from './media-uploads.svelte';

describe('mediaUploads store', () => {
  beforeEach(() => {
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
  });

  afterEach(() => {
    mediaUploads.reset();
    vi.restoreAllMocks();
  });

  it('maps upload and scan stages to monotonically increasing progress below 100%', () => {
    const preparing = overallUploadProgress('preparing', 0, 0, 45);
    const uploading0 = overallUploadProgress('uploading', 0, 0, 45);
    const uploading50 = overallUploadProgress('uploading', 50, 0, 45);
    const uploading100 = overallUploadProgress('uploading', 100, 0, 45);
    const scanning0 = overallUploadProgress('scanning', 100, 0, 45);
    const scanning1 = overallUploadProgress('scanning', 100, 1, 45);
    const scanning5 = overallUploadProgress('scanning', 100, 5, 45);
    const finalizing = overallUploadProgress('finalizing', 100, 5, 45);

    expect(preparing).toBeLessThan(uploading0);
    expect(uploading0).toBeLessThan(uploading50);
    expect(uploading50).toBeLessThan(uploading100);
    expect(uploading100).toBe(scanning0);
    expect(scanning0).toBeLessThan(scanning1);
    expect(scanning1).toBeLessThan(scanning5);
    expect(scanning5).toBeLessThan(finalizing);
    expect(finalizing).toBeLessThan(100);
  });

  it('exposes immediate preview, prevents duplicate uploads, and emits success toast', async () => {
    const key = userAssetKey({ id: '1', origin_domain: 'chat.example' }, 'banner');
    let finish!: (msg: string) => void;

    const first = mediaUploads.start({
      key,
      label: 'Banner',
      previewUrl: 'blob:initial-banner',
      run: async (controls) => {
        controls.setUploadProgress(50);
        expect(mediaUploads.get(key)?.stage).toBe('uploading');
        expect(mediaUploads.get(key)?.progress).toBe(38);
        controls.setScanProgress(2, 45);
        expect(mediaUploads.get(key)?.stage).toBe('scanning');
        controls.setPreview('blob:cropped-banner');
        expect(mediaUploads.previewFor(key)).toBe('blob:cropped-banner');
        expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:initial-banner');
        return new Promise<string>((resolve) => {
          finish = resolve;
        });
      }
    });

    expect(mediaUploads.isActive(key)).toBe(true);
    expect(mediaUploads.previewFor(key)).toBe('blob:cropped-banner');

    const duplicate = await mediaUploads.start({
      key,
      label: 'Banner',
      previewUrl: 'blob:duplicate-banner',
      run: async () => 'Should not run'
    });
    expect(duplicate).toBe(false);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:duplicate-banner');

    finish('Banner updated.');
    expect(await first).toBe(true);
    expect(mediaUploads.isActive(key)).toBe(false);
    expect(mediaUploads.previewFor(key)).toBe('');
    expect(mediaUploads.completions[key]).toBe(1);
    expect(mediaUploads.notifications).toEqual([
      expect.objectContaining({ kind: 'success', message: 'Banner updated.', key })
    ]);
  });

  it('reverts preview immediately and emits error toast when scan or upload fails', async () => {
    const key = guildAssetKey({ id: '9', origin_domain: 'chat.example' }, 'icon');
    const result = await mediaUploads.start({
      key,
      label: 'Guild icon',
      previewUrl: 'blob:rejected-icon',
      run: async () => {
        expect(mediaUploads.previewFor(key)).toBe('blob:rejected-icon');
        throw new Error('The image did not pass media processing.');
      }
    });

    expect(result).toBe(false);
    expect(mediaUploads.isActive(key)).toBe(false);
    expect(mediaUploads.previewFor(key)).toBe('');
    expect(mediaUploads.completions[key]).toBeUndefined();
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:rejected-icon');
    expect(mediaUploads.notifications).toEqual([
      expect.objectContaining({
        kind: 'error',
        message: 'The image did not pass media processing.',
        key
      })
    ]);
  });

  it('builds distinct keys for user, guild, and application assets', () => {
    expect(userAssetKey({ id: '1', origin_domain: 'a.example' }, 'avatar')).not.toBe(
      guildAssetKey({ id: '1', origin_domain: 'a.example' }, 'icon')
    );
    expect(applicationAssetKey('1@a.example', 'cover')).toBe('app:1@a.example:cover');
  });
});
