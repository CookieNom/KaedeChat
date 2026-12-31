// @vitest-environment happy-dom
import { afterEach, describe, expect, it, vi } from 'vitest';
import { flushSync } from 'svelte';
import {
  alertDialog,
  confirmDialog,
  confirmWithInputDialog,
  promptDialog,
  promptWithOptionDialog
} from './dialogs';

function activeDialog() {
  return document.querySelector<HTMLDialogElement>('dialog.kaede-action-dialog');
}

function clickCancel(dialog: HTMLDialogElement) {
  dialog.querySelector<HTMLButtonElement>('button.secondary-button')!.click();
  flushSync();
}

function clickConfirm(dialog: HTMLDialogElement) {
  dialog.querySelector<HTMLButtonElement>('button[type="submit"]')!.click();
  flushSync();
}

afterEach(() => {
  for (const dialog of document.querySelectorAll('dialog.kaede-action-dialog')) {
    dialog.dispatchEvent(new Event('cancel', { cancelable: true }));
    dialog.remove();
  }
  flushSync();
});

describe('Kaede action dialogs', () => {
  it('renders multi-paragraph copy, resolves true on confirm, and prevents duplicate clicks', async () => {
    const trigger = document.createElement('button');
    document.body.appendChild(trigger);
    trigger.focus();

    const promise = confirmDialog({
      title: 'Enable encryption',
      message: 'First warning paragraph.\n\nSecond warning paragraph.',
      confirmLabel: 'Enable',
      wide: true
    });
    flushSync();

    const dialog = activeDialog()!;
    expect(dialog).not.toBeNull();
    expect(dialog.classList.contains('wide')).toBe(true);
    const paragraphs = [...dialog.querySelectorAll('.dialog-copy p')].map((p) =>
      p.textContent?.trim()
    );
    expect(paragraphs).toEqual(['First warning paragraph.', 'Second warning paragraph.']);
    expect(document.activeElement?.textContent?.trim()).toBe('Enable');

    const submit = dialog.querySelector<HTMLButtonElement>('button[type="submit"]')!;
    submit.click();
    submit.click();
    flushSync();

    expect(await promise).toBe(true);
    expect(activeDialog()).toBeNull();
    expect(document.activeElement).toBe(trigger);
    trigger.remove();
  });

  it('focuses cancel by default for danger dialogs and cancels on Escape', async () => {
    const promise = confirmDialog({
      title: 'End Stage',
      message: 'End this Stage for everyone?',
      confirmLabel: 'End Stage',
      danger: true
    });
    flushSync();

    const dialog = activeDialog()!;
    expect(document.activeElement?.textContent?.trim()).toBe('Cancel');
    expect(dialog.querySelector('button.danger-button')?.textContent?.trim()).toBe('End Stage');

    dialog.dispatchEvent(new Event('cancel', { cancelable: true }));
    flushSync();

    expect(await promise).toBe(false);
    expect(activeDialog()).toBeNull();
  });

  it('supports alert dialogs with only a dismiss button', async () => {
    const promise = alertDialog({
      title: 'Safety number',
      message: 'Compare this number.\n\n1234 5678',
      confirmLabel: 'Close'
    });
    flushSync();

    const dialog = activeDialog()!;
    expect(dialog.querySelectorAll('footer button')).toHaveLength(1);
    expect(dialog.querySelector('footer button')?.textContent?.trim()).toBe('Close');

    clickConfirm(dialog);
    await promise;
    expect(activeDialog()).toBeNull();
  });

  it('validates prompt inputs and returns topic + checkbox option on submit', async () => {
    const promise = promptWithOptionDialog({
      title: 'Start Stage',
      inputLabel: 'What is this Stage about?',
      inputDefault: '',
      inputMaxLength: 120,
      inputRequired: true,
      checkboxLabel: 'Notify everyone in this server that the Stage is starting?',
      confirmLabel: 'Start Stage'
    });
    flushSync();

    const dialog = activeDialog()!;
    const submit = dialog.querySelector<HTMLButtonElement>('button[type="submit"]')!;
    const input = dialog.querySelector<HTMLInputElement>('input[type="text"]')!;
    const checkbox = dialog.querySelector<HTMLInputElement>('input[type="checkbox"]')!;
    expect(submit.disabled).toBe(true);

    input.value = '  Q&A Session  ';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    checkbox.checked = true;
    checkbox.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    expect(submit.disabled).toBe(false);

    clickConfirm(dialog);
    expect(await promise).toEqual({ value: 'Q&A Session', checked: true });
  });

  it('disables submit when edit prompt value is unchanged and returns null on cancel', async () => {
    const promise = promptDialog({
      title: 'Edit Stage topic',
      inputLabel: 'Stage topic',
      inputDefault: 'Weekly sync',
      inputRequired: true,
      disableIfUnchanged: true,
      confirmLabel: 'Save topic'
    });
    flushSync();

    const dialog = activeDialog()!;
    const submit = dialog.querySelector<HTMLButtonElement>('button[type="submit"]')!;
    expect(submit.disabled).toBe(true);

    clickCancel(dialog);
    expect(await promise).toBeNull();
  });

  it('supports confirmWithInputDialog for optional audit-log reasons', async () => {
    const promise = confirmWithInputDialog({
      title: 'Revoke access',
      message: 'Revoke access to this channel?',
      inputLabel: 'Audit-log reason (optional)',
      confirmLabel: 'Revoke access',
      danger: true
    });
    flushSync();

    const dialog = activeDialog()!;
    const input = dialog.querySelector<HTMLInputElement>('input[type="text"]')!;
    input.value = 'Rotation';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    clickConfirm(dialog);

    expect(await promise).toEqual({ value: 'Rotation', checked: false });
  });

  it('keeps dialog open and busy while async onSubmit runs', async () => {
    let release!: () => void;
    const onSubmit = vi.fn(
      () =>
        new Promise<void>((resolve) => {
          release = resolve;
        })
    );
    const promise = confirmDialog({
      title: 'Delete item',
      message: 'Delete this item?',
      confirmLabel: 'Delete',
      danger: true,
      onSubmit
    });
    flushSync();

    const dialog = activeDialog()!;
    clickConfirm(dialog);
    clickConfirm(dialog);
    flushSync();

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(dialog.getAttribute('aria-busy')).toBe('true');
    expect(dialog.querySelector<HTMLButtonElement>('button.secondary-button')!.disabled).toBe(true);
    expect(dialog.querySelector<HTMLButtonElement>('button[type="submit"]')!.disabled).toBe(true);

    // Escape is vetoed while busy.
    dialog.dispatchEvent(new Event('cancel', { cancelable: true }));
    flushSync();
    expect(activeDialog()).toBe(dialog);

    release();
    expect(await promise).toBe(true);
    expect(activeDialog()).toBeNull();
  });

  it('queues concurrent dialogs sequentially', async () => {
    const first = confirmDialog({ title: 'First', message: 'One' });
    const second = confirmDialog({ title: 'Second', message: 'Two' });
    flushSync();

    expect(document.querySelectorAll('dialog.kaede-action-dialog')).toHaveLength(1);
    expect(activeDialog()!.querySelector('h2')?.textContent).toBe('First');

    clickConfirm(activeDialog()!);
    expect(await first).toBe(true);
    await vi.waitFor(() => expect(activeDialog()!.querySelector('h2')?.textContent).toBe('Second'));

    clickCancel(activeDialog()!);
    expect(await second).toBe(false);
    expect(activeDialog()).toBeNull();
  });
});
