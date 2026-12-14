// @vitest-environment happy-dom
import { expect, it, vi } from 'vitest';
import { createRawSnippet, flushSync, mount, unmount } from 'svelte';
import AttachmentSpoiler from './AttachmentSpoiler.svelte';
import UploadPreviewTray from './UploadPreviewTray.svelte';

it('does not render spoiler media before explicit reveal, and can hide it again', async () => {
  const render = vi.fn(() => '<img alt="secret image" src="/secret.png" />');
  const component = mount(AttachmentSpoiler, {
    target: document.body,
    props: {
      filename: 'SPOILER_secret.png',
      identity: '123',
      children: createRawSnippet(() => ({ render }))
    }
  });
  flushSync();
  expect(render).not.toHaveBeenCalled();
  expect(document.querySelector('img')).toBeNull();
  flushSync(() =>
    document.querySelector<HTMLButtonElement>('[aria-label="Reveal spoiler attachment"]')!.click()
  );
  expect(document.querySelector('img')).not.toBeNull();
  flushSync(() => document.querySelector<HTMLButtonElement>('.spoiler-hide')!.click());
  expect(document.querySelector('img')).toBeNull();
  await unmount(component);
});

it('provides Discord-style card actions without opening an editor on thumbnail click, and closes the editor easily', async () => {
  const onSpoiler = vi.fn();
  const onRemove = vi.fn();
  const component = mount(UploadPreviewTray, {
    target: document.body,
    props: {
      uploads: [
        {
          key: 'a',
          file: new File(['file'], 'photo.png', { type: 'image/png' }),
          progress: 100,
          status: 'ready'
        }
      ],
      onSpoiler,
      onRemove
    }
  });
  flushSync();

  // Clicking the preview thumbnail itself never pops open a modal pane.
  flushSync(() => document.querySelector<HTMLElement>('.upload-preview-media')!.click());
  expect(document.querySelector('dialog')).toBeNull();

  // Top-right action toolbar toggles spoiler directly on the card.
  flushSync(() => document.querySelector<HTMLButtonElement>('[aria-pressed]')!.click());
  expect(onSpoiler).toHaveBeenCalledWith('a', true);
  expect(onRemove).not.toHaveBeenCalled();

  // Explicit pencil button opens the Modify Attachment dialog.
  const editButton = document.querySelector<HTMLButtonElement>(
    '[aria-label="Edit attachment photo.png"]'
  )!;
  flushSync(() => editButton.click());
  expect(document.querySelector('dialog')?.open).toBe(true);

  const checkbox = document.querySelector<HTMLInputElement>('dialog input[type="checkbox"]')!;
  flushSync(() => {
    checkbox.checked = true;
    checkbox.dispatchEvent(new Event('change', { bubbles: true }));
  });
  expect(onSpoiler).toHaveBeenCalledTimes(2);

  // Closes via top-right close button.
  flushSync(() => document.querySelector<HTMLButtonElement>('dialog .editor-close')!.click());
  expect(document.querySelector('dialog')).toBeNull();

  // Closes via backdrop click on the dialog element.
  flushSync(() => editButton.click());
  const dialog = document.querySelector<HTMLDialogElement>('dialog')!;
  flushSync(() => dialog.dispatchEvent(new MouseEvent('click', { bubbles: true })));
  expect(document.querySelector('dialog')).toBeNull();

  // Closes via Escape key.
  flushSync(() => editButton.click());
  flushSync(() =>
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
  );
  expect(document.querySelector('dialog')).toBeNull();

  // Direct 1-click trash button removes the attachment.
  flushSync(() =>
    document.querySelector<HTMLButtonElement>('[aria-label="Remove photo.png"]')!.click()
  );
  expect(onRemove).toHaveBeenCalledWith('a');

  await unmount(component);
});
