// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { mount, unmount, flushSync, tick } from 'svelte';
import { SvelteMap } from 'svelte/reactivity';
import MediaViewer from './MediaViewer.svelte';
import VideoPlayer from './VideoPlayer.svelte';
import type { Attachment } from '$lib/chat/types';
import { preparedPlayback } from '$lib/media/prepare-video';
import { mediaPreferences, preferenceKey } from '$lib/chat/media-budget';
import { openHevc } from '$lib/media/hevc';
import { authenticatedMedia, downloadAuthenticatedMedia } from '$lib/media/authenticated';

vi.mock('$lib/media/prepare-video', () => ({
  prepareVideo: () => undefined,
  preparedPlayback: vi.fn(() => null),
  queueVideoPreparation: vi.fn()
}));
vi.mock('$lib/media/hevc', () => ({ openHevc: vi.fn() }));
vi.mock('$lib/media/authenticated', () => ({
  attachmentMediaPath: () => '/media/1/original',
  authenticatedMedia: vi.fn((node: HTMLElement, source: { path: string }) => {
    node.setAttribute('src', source.path);
    return { destroy() {} };
  }),
  downloadAuthenticatedMedia: vi.fn()
}));
let component: ReturnType<typeof mount> | undefined;
afterEach(async () => {
  if (component) await unmount(component);
  document.body.replaceChildren();
});

describe('media viewer zoom', () => {
  it('fits images by default and exposes mouse and keyboard zoom controls', async () => {
    const target = document.createElement('div');
    document.body.append(target);
    const closed = vi.fn();
    component = mount(MediaViewer, {
      target,
      props: {
        attachment: {
          id: '1',
          origin_domain: 'chat.example',
          filename: 'photo.png',
          content_type: 'image/png',
          size: 100,
          width: 640,
          height: 480
        } as Attachment,
        onClose: closed
      }
    });
    flushSync();
    const button = (label: string) =>
      document.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`)!;
    let finishDownload!: () => void;
    vi.mocked(downloadAuthenticatedMedia).mockImplementationOnce(
      () =>
        new Promise<void>((resolve) => {
          finishDownload = resolve;
        })
    );
    const downloadButton = button('Download');
    expect(downloadButton.textContent?.trim()).toBe('');
    expect(downloadButton.querySelector('svg')).not.toBeNull();
    downloadButton.click();
    flushSync();
    expect(downloadButton.disabled).toBe(true);
    expect(downloadAuthenticatedMedia).toHaveBeenCalledOnce();
    finishDownload();
    await Promise.resolve();
    await tick();
    expect(downloadButton.disabled).toBe(false);
    const fit = button('Fit image to window');
    expect(fit.textContent?.trim()).toBe('Fit');
    expect(fit.disabled).toBe(true);
    expect(button('Zoom out').disabled).toBe(true);
    button('Zoom in').click();
    await tick();
    const zoomed = Number.parseFloat(fit.textContent!);
    expect(zoomed).toBeGreaterThan(100);
    expect(button('Zoom out').disabled).toBe(false);
    window.dispatchEvent(new KeyboardEvent('keydown', { key: '+' }));
    await tick();
    expect(Number.parseFloat(fit.textContent!)).toBeGreaterThan(zoomed);
    const image = document.querySelector('img')!;
    const wheel = new WheelEvent('wheel', { deltaY: 1, bubbles: true, cancelable: true });
    // Happy DOM does not yet initialize WheelEvent modifier/position fields.
    Object.defineProperties(wheel, {
      ctrlKey: { value: true },
      clientX: { value: 0 },
      clientY: { value: 0 }
    });
    image.dispatchEvent(wheel);
    await tick();
    expect(Number.parseFloat(fit.textContent!)).toBe(zoomed);
    window.dispatchEvent(new KeyboardEvent('keydown', { key: '0' }));
    await tick();
    expect(fit.disabled).toBe(true);
    expect(button('Zoom out').disabled).toBe(true);
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape' }));
    expect(closed).toHaveBeenCalledOnce();
  });

  it('shows a loading spinner instead of unloaded video controls in the preview window until ready', async () => {
    const target = document.createElement('div');
    document.body.append(target);
    component = mount(MediaViewer, {
      target,
      props: {
        attachment: {
          id: '2',
          origin_domain: 'chat.example',
          filename: 'model.mp4',
          content_type: 'video/mp4',
          size: 4096,
          width: null,
          height: null
        } as Attachment,
        onClose: vi.fn()
      }
    });
    flushSync();

    const loading = document.querySelector<HTMLElement>('.media-viewer-stage [role="status"]');
    const video = document.querySelector<HTMLVideoElement>('.media-viewer-stage video')!;
    expect(loading).not.toBeNull();
    expect(loading?.getAttribute('aria-label')).toBe('Loading model.mp4');
    expect(video.controls).toBe(false);
    expect(video.classList.contains('is-loading')).toBe(true);

    video.dispatchEvent(new Event('loadeddata'));
    await tick();

    expect(document.querySelector('.media-viewer-stage [role="status"]')).toBeNull();
    expect(video.controls).toBe(true);
    expect(video.classList.contains('is-loading')).toBe(false);
  });

  it('shows a sized loading placeholder for inline message videos until media data arrives', async () => {
    const target = document.createElement('div');
    document.body.append(target);
    component = mount(VideoPlayer, {
      target,
      props: {
        authenticated: { path: '/media/chat.example/3/original', contentType: 'video/mp4' },
        width: 1024,
        height: 576,
        label: 'clip.mp4'
      }
    });
    flushSync();

    const loading = target.querySelector<HTMLElement>('[role="status"]')!;
    const video = target.querySelector<HTMLVideoElement>('video')!;
    expect(loading.getAttribute('aria-label')).toBe('Loading clip.mp4');
    expect(loading.style.width).toBe('520px');
    expect(video.controls).toBe(false);
    expect(video.classList.contains('is-loading')).toBe(true);

    video.dispatchEvent(new Event('loadeddata'));
    await tick();

    expect(target.querySelector('[role="status"]')).toBeNull();
    expect(video.controls).toBe(true);
    expect(video.classList.contains('is-loading')).toBe(false);
  });

  it('switches a playing MOV to the published MP4 and downloads the selected quality', async () => {
    const original = {
      id: '1',
      origin_domain: 'chat.example',
      filename: 'clip.mov',
      content_type: 'video/quicktime',
      size: 7500000,
      scan_status: 'clean',
      variants: {}
    } as Attachment;
    const active = new SvelteMap([['clip', original]]);
    component = mount(MediaViewer, {
      target: document.body,
      props: {
        get attachment() {
          return active.get('clip')!;
        },
        onClose() {}
      }
    });
    flushSync();
    const video = document.querySelector('video')!;
    const download = document.querySelector<HTMLButtonElement>('button[aria-label="Download"]')!;
    expect(video.getAttribute('src')).toBe('/media/1/original');
    expect(document.querySelector('select')).toBeNull();
    Object.defineProperties(video, { paused: { value: false }, videoWidth: { value: 720 } });
    video.currentTime = 2.3;
    const play = vi.spyOn(video, 'play').mockResolvedValue();
    active.set('clip', {
      ...original,
      variants: { h264: { content_type: 'video/mp4', size: 1300000 } }
    });
    flushSync();
    expect(video.getAttribute('src')).toBe('/media/chat.example/1/h264');
    video.currentTime = 0;
    video.dispatchEvent(new Event('loadedmetadata'));
    expect(video.currentTime).toBe(2.3);
    expect(play).toHaveBeenCalledOnce();
    const selector = document.querySelector('select')!;
    expect(selector.value).toBe('standard');
    download.click();
    await tick();
    expect(downloadAuthenticatedMedia).toHaveBeenLastCalledWith(
      expect.objectContaining({ path: '/media/chat.example/1/h264', contentType: 'video/mp4' }),
      'clip.mp4'
    );
    selector.value = 'source';
    selector.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    expect(video.getAttribute('src')).toBe('/media/1/original');
    download.click();
    await tick();
    expect(downloadAuthenticatedMedia).toHaveBeenLastCalledWith(
      expect.objectContaining({ path: '/media/1/original', contentType: 'video/quicktime' }),
      'clip.mov'
    );
    selector.value = 'standard';
    selector.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    video.dispatchEvent(new Event('error'));
    flushSync();
    expect(video.getAttribute('src')).toBe('/media/1/original');
    expect(selector.value).toBe('source');
  });

  it('reuses the local MOV for desktop fallback when only audio loads', async () => {
    const path = '/media/chat.example/5/original';
    const size = 7600000;
    vi.stubGlobal('__TAURI__', { core: { invoke: vi.fn() } });
    const canPlay = vi.spyOn(HTMLMediaElement.prototype, 'canPlayType').mockReturnValue('');
    vi.mocked(openHevc).mockClear().mockResolvedValueOnce(null);
    vi.mocked(authenticatedMedia).mockImplementationOnce((node) => {
      node.setAttribute('src', 'blob:original');
      return { destroy() {} } as ReturnType<typeof authenticatedMedia>;
    });
    try {
      component = mount(VideoPlayer, {
        target: document.body,
        props: { authenticated: { path, size, contentType: 'video/quicktime' } }
      });
      flushSync();
      const video = document.querySelector('video')!;
      expect(video.getAttribute('src')).toBe('blob:original');
      expect(openHevc).not.toHaveBeenCalled();
      Object.defineProperty(video, 'videoWidth', { value: 0 });
      video.dispatchEvent(new Event('loadedmetadata'));
      await vi.waitFor(() =>
        expect(openHevc).toHaveBeenCalledExactlyOnceWith(
          'blob:original',
          size,
          expect.any(AbortSignal)
        )
      );
    } finally {
      canPlay.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it.each(['error', 'loadedmetadata'])(
    'checks HEVC on %s before reporting a failed video',
    async (event) => {
      const onerror = vi.fn();
      const path = '/media/chat.example/3/original';
      vi.mocked(openHevc).mockResolvedValueOnce(null);
      component = mount(VideoPlayer, {
        target: document.body,
        props: { authenticated: { path, size: 4096, contentType: 'video/mp4' }, onerror }
      });
      flushSync();
      const video = document.querySelector('video')!;
      Object.defineProperty(video, 'videoWidth', { value: 0 });
      video.dispatchEvent(new Event(event));
      expect(onerror).not.toHaveBeenCalled();
      await vi.waitFor(() => expect(onerror).toHaveBeenCalledOnce());
      expect(openHevc).toHaveBeenCalledWith(path, 4096, expect.any(AbortSignal));
    }
  );

  it('offers H.266 only on a disabled decoder and retries the clip after opt-in', async () => {
    const onerror = vi.fn();
    const path = '/media/chat.example/3/original';
    localStorage.setItem(preferenceKey, JSON.stringify({ limit: 0, mode: 'demand' }));
    vi.mocked(openHevc)
      .mockClear()
      .mockResolvedValueOnce('vvc-disabled')
      .mockResolvedValueOnce(null);
    try {
      component = mount(VideoPlayer, {
        target: document.body,
        props: { authenticated: { path, size: 4096, contentType: 'video/mp4' }, onerror }
      });
      flushSync();
      document.querySelector('video')!.dispatchEvent(new Event('error'));
      await vi.waitFor(() =>
        expect(document.querySelector('button')?.textContent).toContain('Enable H.266')
      );
      expect(onerror).not.toHaveBeenCalled();
      const button = document.querySelector('button')!;
      button.click();
      button.click();
      await vi.waitFor(() => expect(onerror).toHaveBeenCalledOnce());
      expect(openHevc).toHaveBeenCalledTimes(2);
      expect(mediaPreferences()).toMatchObject({ vvc: true, limit: 0, mode: 'demand' });
      expect(document.querySelector('button')).toBeNull();
    } finally {
      localStorage.removeItem(preferenceKey);
    }
  });

  it('plays a prepared clip first and recovers from a broken copy using the original MOV only once', async () => {
    const path = '/media/chat.example/4/original';
    vi.mocked(authenticatedMedia).mockClear();
    const onerror = vi.fn();
    vi.mocked(openHevc).mockClear().mockResolvedValueOnce(null);
    vi.mocked(preparedPlayback)
      .mockClear()
      .mockResolvedValueOnce(new Blob(['content'], { type: 'video/mp4' }));
    const create = vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:prepared');
    const revoke = vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
    try {
      component = mount(VideoPlayer, {
        target: document.body,
        props: { authenticated: { path, size: 4096, contentType: 'video/quicktime' }, onerror }
      });
      flushSync();
      const video = document.querySelector('video')!;
      await vi.waitFor(() => expect(video.getAttribute('src')).toBe('blob:prepared'));
      expect(authenticatedMedia).not.toHaveBeenCalled();
      expect(openHevc).not.toHaveBeenCalled();
      video.dispatchEvent(new Event('error'));
      expect(authenticatedMedia).toHaveBeenCalledOnce();
      expect(video.getAttribute('src')).toBe(path);
      video.dispatchEvent(new Event('error'));
      await vi.waitFor(() => expect(onerror).toHaveBeenCalledOnce());
      expect(preparedPlayback).toHaveBeenCalledOnce();
      expect(openHevc).toHaveBeenCalledExactlyOnceWith(path, 4096, expect.any(AbortSignal));
      await unmount(component);
      component = undefined;
      expect(revoke).toHaveBeenCalledWith('blob:prepared');
    } finally {
      create.mockRestore();
      revoke.mockRestore();
    }
  });

  it('allows manual playback when a browser defers preloading the video', () => {
    vi.useFakeTimers();
    try {
      component = mount(VideoPlayer, {
        target: document.body,
        props: {
          authenticated: { path: '/media/chat.example/3/original', contentType: 'video/mp4' },
          label: 'clip.mp4'
        }
      });
      flushSync();
      const video = document.querySelector('video')!;
      expect(video.controls).toBe(false);
      flushSync(() => vi.runOnlyPendingTimers());
      expect(video.controls).toBe(true);
      expect(document.querySelector('[role="status"]')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
});
