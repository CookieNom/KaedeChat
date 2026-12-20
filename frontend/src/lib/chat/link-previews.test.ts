// @vitest-environment happy-dom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { flushSync, tick } from 'svelte';
import { createClassComponent } from 'svelte/legacy';
import { ApiError } from '$lib/api/errors';
import LinkPreview from '$lib/components/LinkPreview.svelte';
import { clearLinkPreviewCache, loadLinkPreview, peekCachedLinkPreview } from './link-previews';

const mocks = vi.hoisted(() => ({
  api: vi.fn(),
  media: vi.fn(),
  resetCallbacks: new Set<() => void>()
}));

vi.mock('$lib/api/client', async (original) => ({
  ...(await original<typeof import('$lib/api/client')>()),
  api: mocks.api
}));

vi.mock('$lib/media/authenticated', async (original) => ({
  ...(await original<typeof import('$lib/media/authenticated')>()),
  authenticatedMedia: mocks.media
}));

vi.mock('./device-cache', async (original) => ({
  ...(await original<typeof import('./device-cache')>()),
  onCacheReset: (cb: () => void) => {
    mocks.resetCallbacks.add(cb);
    return () => mocks.resetCallbacks.delete(cb);
  }
}));

let mounted: ReturnType<typeof createClassComponent> | undefined;

beforeEach(() => {
  clearLinkPreviewCache();
  mocks.api.mockReset();
  mocks.media.mockReset();
});

afterEach(() => {
  mounted?.$destroy();
  mounted = undefined;
  document.body.replaceChildren();
  clearLinkPreviewCache();
});

describe('link preview caching and fallback UX', () => {
  it('deduplicates concurrent fetches, caches positive previews, and clears on cache reset', async () => {
    const url = 'https://shop.example/dp/B0BXYYRQBX';
    mocks.api.mockImplementation(
      async () =>
        new Promise((resolve) =>
          setTimeout(
            () =>
              resolve({
                url,
                title: 'Sunco LED Ceiling Light',
                description: 'Selectable color temperature.',
                site_name: 'Shop',
                media_url: `/api/v1/link-previews/media/${'ab'.repeat(24)}`,
                media_type: 'image'
              }),
            10
          )
        )
    );

    const c1 = new AbortController();
    const c2 = new AbortController();
    const [first, second] = await Promise.all([
      loadLinkPreview(url, c1.signal),
      loadLinkPreview(url, c2.signal)
    ]);

    expect(mocks.api).toHaveBeenCalledTimes(1);
    expect(first).toEqual(second);
    expect(peekCachedLinkPreview(url)).toEqual(first);

    const third = await loadLinkPreview(url, new AbortController().signal);
    expect(third).toEqual(first);
    expect(mocks.api).toHaveBeenCalledTimes(1);

    for (const reset of mocks.resetCallbacks) reset();
    expect(peekCachedLinkPreview(url)).toBeNull();
  });

  it('quietly omits the error banner and negatively caches links without previews', async () => {
    const url = 'https://example.com/no-metadata';
    mocks.api.mockRejectedValue(
      new ApiError('LINK_PREVIEW_UNAVAILABLE', 'A preview could not be loaded for this link.', 422)
    );

    mounted = createClassComponent({
      component: LinkPreview,
      target: document.body,
      props: { url }
    });
    flushSync();
    await vi.waitFor(() => expect(mocks.api).toHaveBeenCalledTimes(1));
    await tick();

    expect(document.querySelector('.link-preview-error')).toBeNull();
    expect(document.querySelector('.link-preview')).toBeNull();
    expect(peekCachedLinkPreview(url)).toEqual({ kind: 'unavailable' });

    mounted.$destroy();
    mounted = createClassComponent({
      component: LinkPreview,
      target: document.body,
      props: { url }
    });
    flushSync();
    await tick();
    expect(mocks.api).toHaveBeenCalledTimes(1);
  });

  it('retains a retryable alert banner for genuine transient server errors', async () => {
    const url = 'https://example.com/transient';
    mocks.api.mockRejectedValueOnce(
      new ApiError(
        'SERVICE_UNAVAILABLE',
        'The service is temporarily unavailable. Try again shortly.',
        503
      )
    );

    mounted = createClassComponent({
      component: LinkPreview,
      target: document.body,
      props: { url }
    });
    flushSync();
    await vi.waitFor(() => expect(document.querySelector('.link-preview-error')).not.toBeNull());

    mocks.api.mockResolvedValueOnce({
      url,
      title: 'Recovered Preview',
      description: 'Loaded on retry.',
      site_name: 'Example',
      media_url: null,
      media_type: null
    });

    document.querySelector<HTMLButtonElement>('.link-preview-error button')!.click();
    await vi.waitFor(() =>
      expect(document.querySelector('.link-preview')?.textContent).toContain('Recovered Preview')
    );
    expect(document.querySelector('.link-preview-error')).toBeNull();
    expect(mocks.api).toHaveBeenCalledTimes(2);
  });
});
