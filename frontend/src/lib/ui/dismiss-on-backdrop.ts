// Use the same cancel event as Escape so dialogs can veto dismissal while saving.
export function dismissOnBackdrop(dialog: HTMLDialogElement) {
  dialog.setAttribute('closedby', 'any');
  if ('closedBy' in HTMLDialogElement.prototype) return;

  // Older webviews deliver backdrop clicks to the dialog itself, as they do for padding.
  function outside(event: MouseEvent) {
    if (event.target !== dialog) return false;
    const { left, right, top, bottom } = dialog.getBoundingClientRect();
    return (
      event.clientX < left ||
      event.clientX >= right ||
      event.clientY < top ||
      event.clientY >= bottom
    );
  }

  let startedOutside = false;
  function start(event: PointerEvent) {
    startedOutside = outside(event);
  }
  function click(event: MouseEvent) {
    if (!startedOutside || !outside(event) || !dialog.open) return;
    if (dialog.dispatchEvent(new Event('cancel', { cancelable: true }))) dialog.close();
  }

  dialog.addEventListener('pointerdown', start);
  dialog.addEventListener('click', click);
  return () => {
    dialog.removeEventListener('pointerdown', start);
    dialog.removeEventListener('click', click);
  };
}
