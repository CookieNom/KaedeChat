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

it('opens an enlarged preview when clicking a queued media thumbnail directly and keeps card actions separate', async () => {
  const onSpoiler = vi.fn();
  const onRemove = vi.fn();
  const component = mount(UploadPreviewTray, {
    target: document.body,
    props: {
      uploads: [
        {
          key: 'a',
          file: new File(['file'], 'SPOILER_photo.png', { type: 'image/png' }),
          progress: 100,
          status: 'ready'
        },
        {
          key: 'b',
          file: new File(['doc'], 'notes.pdf', { type: 'application/pdf' }),
          progress: 100,
          status: 'ready'
        }
      ],
      onSpoiler,
      onRemove
    }
  });
  flushSync();

  // Previewable media renders a button, while non-visual files do not.
  const previewButtons = document.querySelectorAll<HTMLButtonElement>(
    'button.upload-preview-media.previewable'
  );
  expect(previewButtons).toHaveLength(1);
  expect(previewButtons[0].getAttribute('aria-label')).toBe('Preview photo.png');
  expect(document.querySelectorAll('div.upload-preview-media')).toHaveLength(1);

  // Clicking the queued media thumbnail directly opens the enlarged MediaViewer (unblurred, clean name, zoomable, no server download button).
  flushSync(() => previewButtons[0].click());
  const viewer = document.querySelector<HTMLDialogElement>('dialog.media-viewer');
  expect(viewer).not.toBeNull();
  expect(document.querySelector('dialog.attachment-editor-dialog')).toBeNull();
  expect(viewer?.getAttribute('aria-label')).toBe('photo.png');
  expect(viewer?.querySelector('header small')?.textContent).toBe('image/png · 4 B');
  expect(viewer?.querySelector('[aria-label="Download"]')).toBeNull();
  expect(viewer?.querySelector('.media-viewer-image-canvas img')?.getAttribute('src')).toMatch(
    /^blob:/
  );
  expect(viewer?.querySelector('[aria-label="Zoom in"]')).not.toBeNull();

  // Closes enlarged preview via Escape without opening the editor or removing the file.
  flushSync(() =>
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
  );
  expect(document.querySelector('dialog.media-viewer')).toBeNull();

  // Also closes enlarged preview via the backdrop or close button.
  flushSync(() => previewButtons[0].click());
  flushSync(() =>
    document.querySelector<HTMLButtonElement>('[aria-label="Close media viewer"]')!.click()
  );
  expect(document.querySelector('dialog.media-viewer')).toBeNull();

  // Top-right action toolbar toggles spoiler directly on the card.
  flushSync(() => document.querySelector<HTMLButtonElement>('[aria-pressed]')!.click());
  expect(onSpoiler).toHaveBeenCalledWith('a', false);
  expect(onRemove).not.toHaveBeenCalled();

  // Explicit pencil button opens the Modify Attachment dialog.
  const editButton = document.querySelector<HTMLButtonElement>(
    '[aria-label="Edit attachment SPOILER_photo.png"]'
  )!;
  flushSync(() => editButton.click());
  expect(document.querySelector<HTMLDialogElement>('dialog.attachment-editor-dialog')?.open).toBe(
    true
  );

  const checkbox = document.querySelector<HTMLInputElement>('dialog input[type="checkbox"]')!;
  flushSync(() => {
    checkbox.checked = false;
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
    document.querySelector<HTMLButtonElement>('[aria-label="Remove SPOILER_photo.png"]')!.click()
  );
  expect(onRemove).toHaveBeenCalledWith('a');

  await unmount(component);
});
