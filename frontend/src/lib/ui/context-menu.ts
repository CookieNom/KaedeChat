export interface ContextMenuPosition {
  left: number;
  top: number;
}

export function contextMenuPosition(
  pointerX: number,
  pointerY: number,
  menuWidth: number,
  menuHeight: number,
  viewportWidth: number,
  viewportHeight: number,
  margin = 8,
  gap = 4
): ContextMenuPosition {
  const availableRight = viewportWidth - margin;
  const availableBottom = viewportHeight - margin;
  const maximumLeft = Math.max(margin, availableRight - menuWidth);
  const maximumTop = Math.max(margin, availableBottom - menuHeight);
  const preferredLeft =
    pointerX + gap + menuWidth <= availableRight ? pointerX + gap : pointerX - gap - menuWidth;
  const preferredTop =
    pointerY + gap + menuHeight <= availableBottom ? pointerY + gap : pointerY - gap - menuHeight;

  return {
    left: Math.round(Math.min(Math.max(margin, preferredLeft), maximumLeft)),
    top: Math.round(Math.min(Math.max(margin, preferredTop), maximumTop))
  };
}

export function placeContextMenu(element: HTMLElement, pointerX: number, pointerY: number): void {
  const bounds = element.getBoundingClientRect();
  const position = contextMenuPosition(
    pointerX,
    pointerY,
    bounds.width,
    bounds.height,
    window.innerWidth,
    window.innerHeight
  );
  // Property-level CSSOM updates remain compatible with the strict style-src
  // policy; no style attribute is emitted into the server-rendered markup.
  element.style.setProperty('left', `${position.left}px`);
  element.style.setProperty('top', `${position.top}px`);
  element.style.setProperty('right', 'auto');
  element.style.setProperty('bottom', 'auto');
}

export interface MenuRect {
  left: number;
  right: number;
  top: number;
  bottom: number;
  width: number;
  height: number;
}

export function submenuPosition(
  parentRect: Pick<MenuRect, 'left' | 'right'>,
  anchorRect: Pick<MenuRect, 'top'>,
  submenuWidth: number,
  submenuHeight: number,
  viewportWidth: number,
  viewportHeight: number,
  margin = 8,
  gap = 6
): ContextMenuPosition {
  const availableRight = viewportWidth - margin;
  const availableBottom = viewportHeight - margin;
  const maximumLeft = Math.max(margin, availableRight - submenuWidth);
  const maximumTop = Math.max(margin, availableBottom - submenuHeight);

  const rightCandidate = parentRect.right + gap;
  const leftCandidate = parentRect.left - gap - submenuWidth;
  const preferredLeft =
    rightCandidate + submenuWidth <= availableRight
      ? rightCandidate
      : leftCandidate >= margin
        ? leftCandidate
        : maximumLeft;

  return {
    left: Math.round(Math.min(Math.max(margin, preferredLeft), maximumLeft)),
    top: Math.round(Math.min(Math.max(margin, anchorRect.top), maximumTop))
  };
}

export function placeSubmenu(
  submenu: HTMLElement,
  parentMenu: HTMLElement,
  anchorItem: HTMLElement
): void {
  const parentBounds = parentMenu.getBoundingClientRect();
  const anchorBounds = anchorItem.getBoundingClientRect();
  const submenuBounds = submenu.getBoundingClientRect();
  const position = submenuPosition(
    parentBounds,
    anchorBounds,
    submenuBounds.width,
    submenuBounds.height,
    window.innerWidth,
    window.innerHeight
  );
  submenu.style.setProperty('left', `${position.left}px`);
  submenu.style.setProperty('top', `${position.top}px`);
  submenu.style.setProperty('right', 'auto');
  submenu.style.setProperty('bottom', 'auto');
}

const NON_TEXT_INPUT_TYPES = new Set([
  'button',
  'checkbox',
  'color',
  'file',
  'hidden',
  'image',
  'radio',
  'range',
  'reset',
  'submit'
]);

export function shouldAllowNativeContextMenu(target: EventTarget | null): boolean {
  const element =
    target instanceof Element ? target : target instanceof Node ? target.parentElement : null;
  if (!element) return false;
  if (element.closest('textarea, [contenteditable="true"], [contenteditable=""]')) return true;
  const input = element.closest('input');
  if (input) {
    const type = (input.getAttribute('type') || 'text').toLowerCase();
    return !NON_TEXT_INPUT_TYPES.has(type);
  }
  return false;
}
