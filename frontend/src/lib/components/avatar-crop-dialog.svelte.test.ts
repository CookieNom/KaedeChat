// @vitest-environment happy-dom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { flushSync, mount, unmount } from 'svelte';
import AvatarCropDialog from './AvatarCropDialog.svelte';

const pngHeader = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);

let component: ReturnType<typeof mount> | undefined;

beforeEach(() => {
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:emoji-source');
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
  Object.defineProperty(HTMLDialogElement.prototype, 'showModal', {
    configurable: true,
    value(this: HTMLDialogElement) {
      this.open = true;
    }
  });
  Object.defineProperty(HTMLDialogElement.prototype, 'close', {
    configurable: true,
    value(this: HTMLDialogElement) {
      this.open = false;
    }
  });
});

afterEach(async () => {
  if (component) await unmount(component);
  component = undefined;
  document.body.innerHTML = '';
  vi.restoreAllMocks();
});

async function loadImage(naturalWidth: number, naturalHeight: number) {
  await vi.waitFor(() => expect(document.querySelector('dialog img')).not.toBeNull());
  const img = document.querySelector<HTMLImageElement>('dialog img')!;
  Object.defineProperty(img, 'naturalWidth', { value: naturalWidth, configurable: true });
  Object.defineProperty(img, 'naturalHeight', { value: naturalHeight, configurable: true });
  flushSync(() => img.dispatchEvent(new Event('load')));
}

it('restores the previous zoom and crop position when reopening emoji crop', async () => {
  const savedCrop = { x: 0.12, y: 0.18, width: 0.221, height: 0.442 };
  const onSave = vi.fn();

  component = mount(AvatarCropDialog, {
    target: document.body,
    props: {
      file: new File([pngHeader], 'emoji.png', { type: 'image/png' }),
      expression: 'emoji',
      initialCrop: savedCrop,
      initialZoom: 226,
      onSave,
      onCancel: vi.fn()
    }
  });

  await loadImage(1000, 500);

  const slider = document.querySelector<HTMLInputElement>('input[type="range"]')!;
  expect(slider.min).toBe('0');
  expect(slider.max).toBe('100');
  expect(slider.value).toBe('42');
  expect(document.querySelector('dialog label span')?.textContent).toBe('42%');

  flushSync(() => document.querySelector<HTMLButtonElement>('button.primary-button')!.click());

  expect(onSave).toHaveBeenCalledTimes(1);
  const [restoredCrop, restoredZoom] = onSave.mock.calls[0];
  expect(restoredZoom).toBe(226);
  expect(restoredCrop.width).toBeCloseTo(0.221, 3);
  expect(restoredCrop.height).toBeCloseTo(0.442, 3);
  expect(restoredCrop.x).toBeCloseTo(savedCrop.x, 3);
  expect(restoredCrop.y).toBeCloseTo(savedCrop.y, 3);
});

it('derives and clamps zoom from initialCrop when initialZoom is omitted', async () => {
  const onSave = vi.fn();

  component = mount(AvatarCropDialog, {
    target: document.body,
    props: {
      file: new File([pngHeader], 'emoji.png', { type: 'image/png' }),
      expression: 'emoji',
      initialCrop: { x: 0.1, y: 0.1, width: 0.1, height: 0.1 },
      onSave,
      onCancel: vi.fn()
    }
  });

  await loadImage(500, 500);

  const slider = document.querySelector<HTMLInputElement>('input[type="range"]')!;
  expect(slider.value).toBe('100');
  expect(document.querySelector('dialog label span')?.textContent).toBe('100%');

  flushSync(() => {
    slider.value = '50';
    slider.dispatchEvent(new Event('input', { bubbles: true }));
  });
  expect(document.querySelector('dialog label span')?.textContent).toBe('50%');
  flushSync(() => document.querySelector<HTMLButtonElement>('button.primary-button')!.click());
  expect(onSave).toHaveBeenCalledTimes(1);
  expect(onSave.mock.calls[0][1]).toBe(250);
});
