import ActionDialog, { type ActionDialogResult } from '$lib/components/ActionDialog.svelte';
import { mount, unmount } from 'svelte';

export interface ConfirmDialogOptions {
  title: string;
  message: string;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
  wide?: boolean;
  inputLabel?: string;
  inputPlaceholder?: string;
  inputDefault?: string;
  inputMaxLength?: number;
  checkboxLabel?: string;
  checkboxDefault?: boolean;
  onSubmit?: (value: string, checked: boolean) => Promise<void> | void;
}

export interface AlertDialogOptions {
  title: string;
  message: string;
  confirmLabel?: string;
  wide?: boolean;
}

export interface PromptDialogOptions {
  title: string;
  message?: string;
  inputLabel: string;
  inputPlaceholder?: string;
  inputDefault?: string;
  inputMaxLength?: number;
  inputRequired?: boolean;
  inputTrim?: boolean;
  disableIfUnchanged?: boolean;
  validate?: (value: string) => string | null;
  confirmLabel?: string;
  cancelLabel?: string;
  checkboxLabel?: string;
  checkboxDefault?: boolean;
  wide?: boolean;
}

interface InternalDialogOptions {
  kind: 'confirm' | 'alert' | 'prompt';
  title: string;
  message?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  danger?: boolean;
  wide?: boolean;
  inputLabel?: string;
  inputPlaceholder?: string;
  inputDefault?: string;
  inputMaxLength?: number;
  inputRequired?: boolean;
  inputTrim?: boolean;
  disableIfUnchanged?: boolean;
  validate?: (value: string) => string | null;
  checkboxLabel?: string;
  checkboxDefault?: boolean;
  onSubmit?: (value: string, checked: boolean) => Promise<void> | void;
}

let active: Promise<ActionDialogResult> | undefined;

function openActionDialog(options: InternalDialogOptions): Promise<ActionDialogResult> {
  if (typeof document === 'undefined') {
    return Promise.resolve({ confirmed: false });
  }
  const show = () =>
    new Promise<ActionDialogResult>((resolve) => {
      const instance = mount(ActionDialog, {
        target: document.body,
        props: {
          ...options,
          onResolve(result: ActionDialogResult) {
            void unmount(instance);
            resolve(result);
          }
        }
      });
    });

  const result = active ? active.then(show, show) : show();
  active = result;
  const clear = () => {
    if (active === result) active = undefined;
  };
  void result.then(clear, clear);
  return result;
}

export async function confirmDialog(options: ConfirmDialogOptions): Promise<boolean> {
  const result = await openActionDialog({
    kind: 'confirm',
    ...options
  });
  return result.confirmed;
}

export async function confirmWithInputDialog(
  options: ConfirmDialogOptions
): Promise<{ value: string; checked: boolean } | null> {
  const result = await openActionDialog({
    kind: 'confirm',
    ...options
  });
  return result.confirmed ? { value: result.value, checked: result.checked } : null;
}

export async function alertDialog(options: AlertDialogOptions): Promise<void> {
  await openActionDialog({
    kind: 'alert',
    ...options
  });
}

export async function promptDialog(options: PromptDialogOptions): Promise<string | null> {
  const result = await openActionDialog({
    kind: 'prompt',
    ...options
  });
  return result.confirmed ? result.value : null;
}

export async function promptWithOptionDialog(
  options: PromptDialogOptions
): Promise<{ value: string; checked: boolean } | null> {
  const result = await openActionDialog({
    kind: 'prompt',
    ...options
  });
  return result.confirmed ? { value: result.value, checked: result.checked } : null;
}
